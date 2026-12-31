"""Different moments of one source are not perceptual-hash duplicates (ROUND-SPEC.md).

Written strictly from ROUND-SPEC.md, INTERFACES.md, and existing test helpers (never reading autoclip/src).

Covers:
  Rule 1: ClipRecord.segments stores source time windows [{"start": s, "end": e}] taken from the engine
      render entry (empty list when absent) and survives the database round trip.
  Rule 2: In the posting scan (loop.scan_clips), a ready clip whose phash is within PHASH_MAX_DISTANCE
      of a posted or in-flight clip on that platform is NOT a duplicate when both clips have the same
      non-empty source_sha256 (read from the clips table column), both have non-empty segments, and the
      summed window overlap is at most PHASH_SAME_SOURCE_MAX_OVERLAP = 0.2 of the shorter clip's total
      window length. Every other case keeps the existing duplicate behaviour.
  Rule 3: known_phashes sent to the engine for a clip job leaves out hashes of clips from the same
      non-empty source_sha256, keeps hashes from other sources, and sends all hashes when no source id
      is given.
  Rule 4: Exclusion, counters, reason text, and read-only scans (mark=False, dry_run=True, remote.tick)
      stay unchanged.

Assumptions where the spec leaves detail open (marked ASSUMPTION where used):
  * loop.PHASH_SAME_SOURCE_MAX_OVERLAP is exposed as a module-level constant on autoclip.loop with
    value 0.2, alongside loop.PHASH_MAX_DISTANCE.
  * For a clip job with source S, the options sent to the engine are observed at the clip._run_pipeline
    seam used by test_research_loop.py (driving the real clip.run and clip.build_options without
    assuming the internal parameter name of clip.build_options).
  * Degenerate zero-length or reversed segments (total window length <= 0) never divide by zero and
    fall back to the existing duplicate behaviour.
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import iso, make_campaign
from loopkit import neutralize_stages, pick_campaign
from test_remote import NOW, Desk
from test_remote_visibility import MUSIC_NICHE, plan_of
from test_selfheal_loop import install_post, install_submit, post_result

ACTIVE = {"instagram", "youtube"}
BOTH = ["instagram", "youtube"]

# Spec real-footage numbers (ROUND-SPEC.md Expected)
SEG_A = [{"start": 1075.17, "end": 1121.083}]       # length 45.913 s
SEG_B_DISJOINT = [{"start": 1122.744, "end": 1148.008}]  # length 25.264 s, overlap 0.0 s
SEG_B_OVERLAP = [{"start": 1100.0, "end": 1140.0}]  # length 40.0 s, overlap 21.083 s (share 0.527)

HASH_ZERO = "0000000000000000"
HASH_POD = "ab12cd34ef56ab12"
SRC_S = "a" * 64
SRC_T = "b" * 64
SRC_V = "c" * 64


def hex_at_distance(base_hex: str, bits: int) -> str:
    """Return a 16-char hex 64-bit hash at exact Hamming distance `bits` from `base_hex`."""
    val = int(base_hex, 16) ^ ((1 << bits) - 1)
    return f"{val:016x}"


# ----------------------------------------------------------------------------------------------------------------
# World fixture: two active Instagram accounts (ig1, ig2) and one YouTube account (yt1), all podcasts niche.
# ----------------------------------------------------------------------------------------------------------------
class PhashWorld:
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

    def add_campaign(self, cid: str, title: str, *, status: str = "joined", platforms=None):
        plats = list(BOTH if platforms is None else platforms)
        c = make_campaign(
            id=cid,
            url=f"https://www.contentrewards.example/c/{cid}",
            title=title,
            platforms=plats,
            cpm_by_platform={p: 3.0 for p in plats},
        )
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
                (sha, campaign_id, str(src_path), iso(NOW - timedelta(days=1))),
            )
            self.env.conn.commit()
        return sha

    def add_clip(
        self,
        name: str,
        *,
        source_sha256: str = SRC_S,
        phash: str = HASH_POD,
        segments: list[dict] | None = None,
        include_segments_key: bool = True,
        json_source_sha256: str | None = None,
        status: str = "ready",
        platform: str = "instagram",
        score: float = 80.0,
        campaign_id: str = "cr-pod",
    ) -> str:
        self.ensure_source(source_sha256, campaign_id=campaign_id)
        clip_id = f"clip-{self._next():04d}-{name}"
        path = self.tmp / f"{clip_id}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        payload = {
            "id": clip_id,
            "campaign_id": campaign_id,
            "path": str(path),
            "duration_s": 32.0,
            "score": float(score),
            "best_platform": platform,
            "originality": ["context_card"],
            "caption_preset": "bold",
            "card_style": "a",
            "phash": phash,
            "caption_text": f"He quit a six figure job for this one idea number{self._seq} variant{self._seq}",
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"],
            "title": "He quit a six figure job",
        }
        if json_source_sha256 is not None:
            payload["source_sha256"] = json_source_sha256
        elif source_sha256:
            payload["source_sha256"] = source_sha256
        if include_segments_key and segments is not None:
            payload["segments"] = list(segments)
        self.env.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (clip_id, campaign_id, source_sha256, str(path), json.dumps(payload),
             float(score), status, iso(NOW - timedelta(hours=6))),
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
        if status == "published":
            self.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        self.env.conn.commit()
        return int(pid)

    def acct(self, account_id: str = "ig1"):
        return next(a for a in self.env.cfg.accounts if a.id == account_id)

    def scan(self, account_id: str = "ig1", *, mark: bool = False):
        from autoclip import loop

        return loop.scan_clips(self.env.conn, self.acct(account_id), NOW, None, set(ACTIVE), mark=mark)

    def clip_status(self, clip_id: str) -> str:
        return self.env.rows("SELECT status FROM clips WHERE id=?", (clip_id,))[0][0]

    def clips_snapshot(self) -> list[tuple]:
        return self.env.rows("SELECT * FROM clips ORDER BY id")

    def tick(self, now=NOW) -> dict:
        return self.desk.tick(now=now)


def cand_records(cands) -> list:
    out = []
    for c in cands:
        rec = next(x for x in (c if isinstance(c, (tuple, list)) else (c,)) if hasattr(x, "campaign_id"))
        out.append(rec)
    return out


def cand_ids(cands) -> list[str]:
    return [str(r.id) for r in cand_records(cands)]


class FakePipeline:
    """Replaces clip._run_pipeline: records options.json and writes scripted render.json and score.json."""

    def __init__(self, tmp_path: Path, outputs_factory) -> None:
        self.root = tmp_path / "fake-jobs"
        self.outputs_factory = outputs_factory
        self.options: list[dict] = []
        self._n = 0

    def __call__(self, cfg, source, options_file):
        self.options.append(json.loads(Path(options_file).read_text(encoding="utf-8")))
        self._n += 1
        job = self.root / f"job-{self._n}"
        job.mkdir(parents=True, exist_ok=True)
        outputs = self.outputs_factory(job, source)
        (job / "render.json").write_text(json.dumps({"outputs": outputs}))
        (job / "score.json").write_text(json.dumps({
            "clips": [{"summary": f"He quit a six figure job for this one idea number{self._n}x{i} variant{self._n}x{i}"}
                      for i, _ in enumerate(outputs)]
        }))
        return job, {"ok": True}


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def world(make_env, tmp_path, monkeypatch, public):
    import autoclip.clip as clipmod

    public.result = False
    created = iso((NOW - timedelta(days=12)).replace(hour=0, minute=0, second=0, microsecond=0))
    accounts = [
        {"id": "ig1", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "ig2", "platform": "instagram", "niche": MUSIC_NICHE, "created_at": created},
        {"id": "yt1", "platform": "youtube", "niche": MUSIC_NICHE, "created_at": created},
    ]
    env = make_env(accounts)
    real_clip_run = clipmod.run
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    return PhashWorld(env, Desk(env, tmp_path, monkeypatch), tmp_path)


# ================================================================================================================
# Rule 1: ClipRecord.segments, extraction from engine render.json, and DB round trip
# ================================================================================================================
def test_rule1_clip_record_segments_defaults_to_empty_and_stores_windows():
    from autoclip.types import ClipRecord

    bare = ClipRecord(id="c-empty", campaign_id="cr-1", source_sha256=SRC_S, path="/tmp/c-empty.mp4")
    assert bare.segments == []

    with_segs = ClipRecord(
        id="c-segs",
        campaign_id="cr-1",
        source_sha256=SRC_S,
        path="/tmp/c-segs.mp4",
        segments=list(SEG_A),
    )
    assert with_segs.segments == SEG_A


def test_rule1_clip_run_stores_segments_from_render_entries_and_empty_when_absent(world, tmp_path, monkeypatch):
    from autoclip import clip, db
    from autoclip.types import Source

    multi = [{"start": 10.5, "end": 25.0}, {"start": 60.25, "end": 82.75}]

    def make_outputs(job: Path, _source):
        out = []
        specs = [
            ("clip0.mp4", SEG_A),
            ("clip1.mp4", multi),
            ("clip2.mp4", None),   # no "segments" key in render entry
            ("clip3.mp4", []),     # empty "segments" list
        ]
        for idx, (fname, segs) in enumerate(specs):
            mp4 = job / fname
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
            entry = {
                "clip": idx,
                "path": str(mp4),
                "duration": 32.0,
                "score": 85.0 - idx,
                "best_platform": "instagram",
                "originality": ["context_card"],
                "caption_preset": "bold",
                "card_style": "a",
                "phash": f"ab12cd34ef56ab1{idx}",
            }
            if segs is not None:
                entry["segments"] = segs
            out.append(entry)
        return out

    pipe = FakePipeline(tmp_path, make_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    src_path = tmp_path / "episode.mp4"
    src_path.write_bytes(b"EPISODE")
    src = Source(campaign_id=world.campaign.id, path=str(src_path), sha256=SRC_S)
    db.save_source(world.env.conn, src)

    records = clip.run(world.env.conn, world.env.cfg, src, world.campaign)
    assert len(records) == 4
    by_score = sorted(records, key=lambda r: r.score, reverse=True)
    assert by_score[0].segments == SEG_A
    assert by_score[1].segments == multi
    assert by_score[2].segments == []
    assert by_score[3].segments == []

    # Verify the DB json column holds the segments as well
    for rec, expected in zip(by_score, [SEG_A, multi, [], []]):
        raw = world.env.rows("SELECT json FROM clips WHERE id=?", (rec.id,))[0][0]
        stored = json.loads(raw)
        assert stored.get("segments") == expected


def test_rule1_segments_survive_database_round_trip_through_save_clip_and_scan_clips(world, tmp_path):
    from autoclip import db, loop
    from autoclip.types import ClipRecord

    multi = [{"start": 100.0, "end": 120.5}, {"start": 300.25, "end": 325.0}]
    world.ensure_source(SRC_S)

    p1 = tmp_path / "rt-single.mp4"
    p2 = tmp_path / "rt-multi.mp4"
    p3 = tmp_path / "rt-empty.mp4"
    for p in (p1, p2, p3):
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

    r1 = ClipRecord(
        id="rt-single", campaign_id=world.campaign.id, source_sha256=SRC_S, path=str(p1),
        duration_s=45.913, score=90.0, best_platform="instagram", originality=["context_card"],
        caption_preset="bold", card_style="a", phash="1111111111111111",
        caption_text="hook one", hashtags=["#podcast"], title="t1", segments=SEG_A,
    )
    r2 = ClipRecord(
        id="rt-multi", campaign_id=world.campaign.id, source_sha256=SRC_S, path=str(p2),
        duration_s=45.25, score=85.0, best_platform="instagram", originality=["context_card"],
        caption_preset="bold", card_style="a", phash="2222222222222222",
        caption_text="hook two", hashtags=["#podcast"], title="t2", segments=multi,
    )
    r3 = ClipRecord(
        id="rt-empty", campaign_id=world.campaign.id, source_sha256=SRC_S, path=str(p3),
        duration_s=30.0, score=80.0, best_platform="instagram", originality=["context_card"],
        caption_preset="bold", card_style="a", phash="3333333333333333",
        caption_text="hook three", hashtags=["#podcast"], title="t3", segments=[],
    )
    for r in (r1, r2, r3):
        db.save_clip(world.env.conn, r)

    # Fresh SQLite connection to prove persistence on disk
    fresh_conn = db.connect(world.env.cfg)
    try:
        for cid, expected in [("rt-single", SEG_A), ("rt-multi", multi), ("rt-empty", [])]:
            stored = json.loads(fresh_conn.execute("SELECT json FROM clips WHERE id=?", (cid,)).fetchone()[0])
            assert stored["segments"] == expected

        cands, stats = loop.scan_clips(fresh_conn, world.acct("ig1"), NOW, None, set(ACTIVE), mark=False)
        assert stats["ready"] == 3
        loaded = {str(r.id): r for r in cand_records(cands)}
        assert loaded["rt-single"].segments == SEG_A
        assert loaded["rt-multi"].segments == multi
        assert loaded["rt-empty"].segments == []
    finally:
        fresh_conn.close()


def test_rule1_legacy_db_row_without_segments_key_loads_as_empty_list(world):
    cid = world.add_clip("legacy", source_sha256=SRC_S, phash="4444444444444444",
                         segments=None, include_segments_key=False)
    cands, stats = world.scan("ig1", mark=False)
    assert stats["ready"] == 1
    recs = cand_records(cands)
    assert len(recs) == 1 and str(recs[0].id) == cid
    assert recs[0].segments == []


# ================================================================================================================
# Rule 2: Constant and spec Expected cases (real numbers)
# ================================================================================================================
def test_rule2_same_source_max_overlap_constant_is_0_2(loop):
    # ASSUMPTION: PHASH_SAME_SOURCE_MAX_OVERLAP is exposed on autoclip.loop with value 0.2.
    assert loop.PHASH_SAME_SOURCE_MAX_OVERLAP == 0.2


def test_expected1_same_source_disjoint_moments_same_hash_is_picked_not_excluded(world):
    """Spec Expected 1: A (source S, 1075.17..1121.083) posted, B (source S, 1122.744..1148.008) ready, same hash."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b]
    assert stats["ready"] == 1
    assert stats["duplicate"] == 0
    assert world.clip_status(b) == "ready", "B must not be marked excluded"


def test_expected1_end_to_end_post_stage_picks_and_posts_disjoint_same_source_moment(world, monkeypatch):
    """Spec Expected 1 end to end: real loop.post_stage picks and posts B."""
    from autoclip import loop

    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)

    # Dry run and remote tick plan to post B
    dry = loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=True)[0]
    assert dry["action"] == "would_post", dry
    assert plan_of(world.tick())["ig1"]["action"] == "would_post"

    # Real post stage uploads B
    posted_stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)
    assert len(posted_stub.calls) == 1
    assert world.clip_status(b) != "excluded"


def test_expected2_same_source_overlapping_moments_0_53_is_excluded_as_duplicate(world):
    """Spec Expected 2: A (1075.17..1121.083) posted, B (1100.0..1140.0, overlap 21.083/40 = 0.53) excluded."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_OVERLAP)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["ready"] == 0
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"
    stored = json.loads(world.env.rows("SELECT json FROM clips WHERE id=?", (b,))[0][0])
    assert "duplicate_phash" in str(stored.get("exclude_reason", "")), stored


def test_expected2_end_to_end_post_stage_excludes_overlapping_same_source_moment(world, monkeypatch):
    """Spec Expected 2 end to end: real loop.post_stage does not post B and marks it excluded."""
    from autoclip import loop

    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_OVERLAP)

    posted_stub = install_post(monkeypatch, post_result("published"))
    install_submit(monkeypatch)
    loop.post_stage(world.env.conn, world.env.cfg, now=NOW, account_id="ig1", dry_run=False)
    assert posted_stub.calls == []
    assert world.clip_status(b) == "excluded"


def test_expected3_same_hash_different_sources_is_excluded_even_with_disjoint_segments(world):
    """Spec Expected 3: same hash, different sources S and T -> excluded as today."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_T, phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["ready"] == 0
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


@pytest.mark.parametrize("b_segments, b_has_key", [
    (None, False),  # older row with no "segments" key in JSON
    ([], True),     # explicit empty segments list
], ids=["no_key_older_row", "empty_list"])
def test_expected4_same_source_ready_clip_without_segments_is_excluded(world, b_segments, b_has_key):
    """Spec Expected 4: same source, ready clip B has no segments -> excluded as today."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD,
                       segments=b_segments, include_segments_key=b_has_key)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


@pytest.mark.parametrize("a_segments, a_has_key", [
    (None, False),  # older posted row with no "segments" key
    ([], True),     # explicit empty segments list
], ids=["posted_no_key", "posted_empty_list"])
def test_rule2_same_source_posted_clip_without_segments_excludes_ready_clip(world, a_segments, a_has_key):
    """Rule 2: missing segments on the posted side also keeps the existing duplicate behaviour."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD,
                       segments=a_segments, include_segments_key=a_has_key)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


@pytest.mark.parametrize("a_sha, b_sha", [
    ("", ""),
    ("", SRC_S),
    (SRC_S, ""),
], ids=["both_empty", "posted_empty", "ready_empty"])
def test_rule2_missing_source_id_keeps_duplicate_behaviour(world, a_sha, b_sha):
    """Rule 2: both clips must have the same NON-EMPTY source_sha256."""
    a = world.add_clip("a", source_sha256=a_sha, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=b_sha, phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


def test_rule2_source_sha256_is_read_from_clips_table_column_not_json(world):
    """Rule 2: clips.source_sha256 column is authoritative when JSON omits or disagrees with it."""
    # Column has SRC_S on both, JSON has wrong/missing source_sha256 -> same source -> NOT duplicate
    a = world.add_clip("a-col", source_sha256=SRC_S, json_source_sha256="json-wrong-a",
                       phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b-col", source_sha256=SRC_S, json_source_sha256="",
                       phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b]
    assert stats["duplicate"] == 0
    assert world.clip_status(b) == "ready"


def test_rule2_different_source_sha256_column_wins_over_matching_json_field(world):
    """Rule 2 converse: columns differ (S vs T) even though JSON says S on both -> duplicate."""
    a = world.add_clip("a-col", source_sha256=SRC_S, json_source_sha256=SRC_S,
                       phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b-col", source_sha256=SRC_T, json_source_sha256=SRC_S,
                       phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


# ================================================================================================================
# Rule 2: The 0.2 overlap boundary and shorter-clip denominator
# ================================================================================================================
@pytest.mark.parametrize("seg_b, label", [
    ([{"start": 90.0, "end": 140.0}], "exact_0.2"),      # overlap 10.0 / 50.0 == 0.2 (allowed: "at most 0.2")
    ([{"start": 90.5, "end": 140.5}], "below_0.19"),     # overlap 9.5 / 50.0 == 0.19
    ([{"start": 100.0, "end": 150.0}], "touching_0.0"),  # touching endpoint: overlap 0.0
], ids=["exact_0.2", "below_0.19", "touching_0.0"])
def test_rule2_overlap_at_or_below_0_2_boundary_is_not_duplicate(world, seg_b, label):
    """Overlap <= 0.2 of shorter clip's window length (including exact 0.2) is NOT a duplicate."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 0.0, "end": 100.0}])
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b], f"{label} should be offered"
    assert stats["duplicate"] == 0
    assert world.clip_status(b) == "ready"


@pytest.mark.parametrize("seg_b, label", [
    ([{"start": 89.9, "end": 139.9}], "just_above_0.202"),  # overlap 10.1 / 50.0 == 0.202
    ([{"start": 89.5, "end": 139.5}], "above_0.21"),        # overlap 10.5 / 50.0 == 0.21
    ([{"start": 20.0, "end": 50.0}], "contained_1.0"),      # fully inside A: overlap 30 / 30 == 1.0
], ids=["just_above_0.202", "above_0.21", "contained_1.0"])
def test_rule2_overlap_above_0_2_boundary_is_duplicate(world, seg_b, label):
    """Overlap strictly above 0.2 of shorter clip's window length IS a duplicate."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 0.0, "end": 100.0}])
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == [], f"{label} must be treated as duplicate"
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


@pytest.mark.parametrize("seg_a, seg_b", [
    # Ready clip B is shorter (25 s vs 100 s): overlap 6 s -> 6/100 = 0.06, 6/25 = 0.24 > 0.2
    ([{"start": 0.0, "end": 100.0}], [{"start": 94.0, "end": 119.0}]),
    # Posted clip A is shorter (25 s vs 100 s): overlap 6 s -> 6/100 = 0.06, 6/25 = 0.24 > 0.2
    ([{"start": 0.0, "end": 25.0}], [{"start": 19.0, "end": 119.0}]),
], ids=["ready_is_shorter", "posted_is_shorter"])
def test_rule2_overlap_ratio_uses_shorter_clip_in_both_directions(world, seg_a, seg_b):
    """Denominator is min(len(A), len(B)), whether A or B is the shorter clip."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=seg_a)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


def test_rule2_zero_length_degenerate_segment_does_not_crash_and_is_duplicate(world):
    # ASSUMPTION: a zero-length segment (total length 0) does not divide by zero and falls back to duplicate.
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 10.0, "end": 10.0}])
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


# ================================================================================================================
# Rule 2 / Expected 6: Multi-segment overlap summed over all window pairs
# ================================================================================================================
def test_expected6_multi_segment_overlap_summed_above_0_2_is_duplicate(world):
    """Two pairs each overlap 5 s (5/40 = 0.125 <= 0.2 alone), but sum is 10/40 = 0.25 > 0.2 -> duplicate."""
    seg_a = [{"start": 100.0, "end": 120.0}, {"start": 200.0, "end": 220.0}]  # 40 s
    seg_b = [{"start": 115.0, "end": 135.0}, {"start": 215.0, "end": 235.0}]  # 40 s
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=seg_a)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


def test_expected6_multi_segment_one_window_overlapping_two_windows_sums_both_pairs(world):
    """Single window [100,140] overlaps [95,105] (5 s) and [135,165] (5 s): sum 10/40 = 0.25 > 0.2 -> duplicate."""
    seg_a = [{"start": 100.0, "end": 140.0}]                                 # 40 s
    seg_b = [{"start": 95.0, "end": 105.0}, {"start": 135.0, "end": 165.0}]  # 10 + 30 = 40 s
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=seg_a)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cands == []
    assert stats["duplicate"] == 1
    assert world.clip_status(b) == "excluded"


@pytest.mark.parametrize("seg_a, seg_b", [
    # Sum 4 + 4 = 8 s out of 40 s == exact 0.2
    ([{"start": 100.0, "end": 120.0}, {"start": 200.0, "end": 220.0}],
     [{"start": 116.0, "end": 136.0}, {"start": 216.0, "end": 236.0}]),
    # Sum 3 + 3 = 6 s out of 40 s == 0.15
    ([{"start": 100.0, "end": 120.0}, {"start": 200.0, "end": 220.0}],
     [{"start": 117.0, "end": 137.0}, {"start": 217.0, "end": 237.0}]),
    # Interleaved disjoint windows (bounding boxes [10,100] and [40,130] overlap, but pairwise overlap is 0)
    ([{"start": 10.0, "end": 30.0}, {"start": 80.0, "end": 100.0}],
     [{"start": 40.0, "end": 60.0}, {"start": 110.0, "end": 130.0}]),
], ids=["sum_exact_0.2", "sum_0.15", "interleaved_disjoint"])
def test_expected6_multi_segment_summed_overlap_at_or_below_0_2_is_not_duplicate(world, seg_a, seg_b):
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=seg_a)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=seg_b)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b]
    assert stats["duplicate"] == 0
    assert world.clip_status(b) == "ready"


# ================================================================================================================
# Rule 2: Near phash (PHASH_MAX_DISTANCE), in-flight posts, multiple posted clips, accounts & platforms
# ================================================================================================================
def test_rule2_near_phash_within_max_distance_applies_same_source_moment_rule(world, loop):
    """Hashes within PHASH_MAX_DISTANCE (distance 1 and exact PHASH_MAX_DISTANCE) follow the same rule."""
    max_d = loop.PHASH_MAX_DISTANCE
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_ZERO, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")

    b_dist1 = world.add_clip("b-d1", source_sha256=SRC_S, phash=hex_at_distance(HASH_ZERO, 1),
                             segments=SEG_B_DISJOINT)
    b_dist_max = world.add_clip("b-dmax", source_sha256=SRC_S, phash=hex_at_distance(HASH_ZERO, max_d),
                                segments=SEG_B_DISJOINT)
    b_overlap = world.add_clip("b-ov", source_sha256=SRC_S, phash=hex_at_distance(HASH_ZERO, max_d),
                               segments=SEG_B_OVERLAP)
    b_diff_src = world.add_clip("b-diff", source_sha256=SRC_T, phash=hex_at_distance(HASH_ZERO, 1),
                                segments=SEG_B_DISJOINT)

    cands, stats = world.scan("ig1", mark=True)
    assert set(cand_ids(cands)) == {b_dist1, b_dist_max}
    assert stats["ready"] == 2
    assert stats["duplicate"] == 2
    assert world.clip_status(b_dist1) == "ready"
    assert world.clip_status(b_dist_max) == "ready"
    assert world.clip_status(b_overlap) == "excluded"
    assert world.clip_status(b_diff_src) == "excluded"


def test_rule2_control_hash_beyond_phash_max_distance_is_never_duplicate(world, loop):
    """Unchanged control: Hamming distance PHASH_MAX_DISTANCE + 1 is not a duplicate even when identical window."""
    far_hash = hex_at_distance(HASH_ZERO, loop.PHASH_MAX_DISTANCE + 1)
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_ZERO, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b-far", source_sha256=SRC_T, phash=far_hash, segments=SEG_A)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b]
    assert stats["duplicate"] == 0
    assert world.clip_status(b) == "ready"


@pytest.mark.parametrize("post_status", ["unknown", "pending"])
def test_rule2_in_flight_post_allows_disjoint_same_source_and_blocks_overlapping(world, post_status):
    """Rule 2 covers both posted and in-flight clips on the platform."""
    a = world.add_clip("a-inflight", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A, status="posted")
    world.add_post(a, account_id="ig1", platform="instagram", status=post_status)
    b_ok = world.add_clip("b-ok", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)
    b_dup = world.add_clip("b-dup", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_OVERLAP)

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b_ok]
    assert stats["ready"] == 1
    assert stats["duplicate"] == 1
    assert world.clip_status(b_ok) == "ready"
    assert world.clip_status(b_dup) == "excluded"


def test_rule2_multiple_posted_clips_with_same_hash_checks_every_posted_clip(world):
    """A ready clip is exempt only if EVERY matching posted clip on the platform is a disjoint same-source moment."""
    a1 = world.add_clip("a1", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 100.0, "end": 140.0}])
    a2 = world.add_clip("a2", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 300.0, "end": 340.0}])
    world.add_post(a1, account_id="ig1", platform="instagram", status="published", hours_ago=12)
    world.add_post(a2, account_id="ig1", platform="instagram", status="published", hours_ago=8)

    b_clear = world.add_clip("b-clear", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 500.0, "end": 540.0}])
    b_hits_a2 = world.add_clip("b-hits-a2", source_sha256=SRC_S, phash=HASH_POD, segments=[{"start": 310.0, "end": 350.0}])

    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [b_clear]
    assert stats["duplicate"] == 1
    assert world.clip_status(b_clear) == "ready"
    assert world.clip_status(b_hits_a2) == "excluded"

    # Now a third posted clip from a DIFFERENT source T also carries HASH_POD -> b_clear becomes a duplicate
    a3 = world.add_clip("a3-other", source_sha256=SRC_T, phash=HASH_POD, segments=[{"start": 900.0, "end": 940.0}])
    world.add_post(a3, account_id="ig1", platform="instagram", status="published", hours_ago=4)

    cands2, stats2 = world.scan("ig1", mark=True)
    assert cands2 == []
    assert stats2["duplicate"] == 1
    assert world.clip_status(b_clear) == "excluded"


def test_rule2_second_account_on_same_platform_disjoint_allowed_and_overlap_excluded(world):
    """ig1 posted A on Instagram; ig2 (also Instagram) allows disjoint B and excludes overlapping C."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b_ok = world.add_clip("b-ok", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_DISJOINT)
    b_dup = world.add_clip("b-dup", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_OVERLAP)

    cands, stats = world.scan("ig2", mark=True)
    assert cand_ids(cands) == [b_ok]
    assert stats["duplicate"] == 1
    assert world.clip_status(b_ok) == "ready"
    assert world.clip_status(b_dup) == "excluded"


def test_rule2_control_other_platform_post_never_blocks_youtube(world):
    """Unchanged control: Instagram post does not block YouTube even with identical hash and segments."""
    a = world.add_clip("a-ig", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A, platform="instagram")
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b_yt = world.add_clip("b-yt", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A, platform="youtube")

    cands, stats = world.scan("yt1", mark=True)
    assert cand_ids(cands) == [b_yt]
    assert stats["duplicate"] == 0
    assert world.clip_status(b_yt) == "ready"


# ================================================================================================================
# Rule 3 / Expected 5: known_phashes sent to the engine for a clip job
# ================================================================================================================
def _dummy_outputs(job: Path, _source):
    mp4 = job / "clip0.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 1024)
    return [{
        "clip": 0, "path": str(mp4), "duration": 30.0, "score": 80.0,
        "best_platform": "instagram", "originality": ["context_card"],
        "caption_preset": "bold", "card_style": "a", "phash": "9999999999999999",
        "segments": [{"start": 500.0, "end": 530.0}],
    }]


def _posted_clip(world, name, **kw):
    """A clip that counts for known_phashes: it has a real published post row (status alone does not count)."""
    kw["status"] = "posted"
    cid = world.add_clip(name, **kw)
    world.add_post(cid, account_id="ig1", platform="instagram", status="published")
    return cid


def test_expected5_clip_job_for_source_s_excludes_s_hashes_and_keeps_t_hashes(world, tmp_path, monkeypatch):
    """Spec Expected 5: clip job for source S gets T's hashes and none of S's; job for T gets S's and none of T's."""
    from autoclip import clip, db
    from autoclip.types import Source

    world.add_campaign("cr-prev", "Earlier Podcast Campaign")
    h_s1, h_s2 = "aaaa111111111111", "aaaa222222222222"
    h_t1, h_t2 = "bbbb111111111111", "bbbb222222222222"
    h_empty = "eeee111111111111"

    _posted_clip(world, "s1", source_sha256=SRC_S, phash=h_s1, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "s2", source_sha256=SRC_S, phash=h_s2, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "t1", source_sha256=SRC_T, phash=h_t1, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "t2", source_sha256=SRC_T, phash=h_t2, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "e1", source_sha256="", phash=h_empty, status="posted", campaign_id="cr-prev")
    # Contrast: clips of other sources that were never posted add nothing.
    h_unposted = "cccc111111111111"
    world.add_clip("u1", source_sha256=SRC_T, phash=h_unposted, status="ready", campaign_id="cr-prev")
    world.add_clip("u2", source_sha256=SRC_S, phash=h_unposted, status="excluded", campaign_id="cr-prev")

    pipe = FakePipeline(tmp_path, _dummy_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    # ASSUMPTION: driving clip.run observes the exact options sent to the engine via clip._run_pipeline.
    src_s = Source(campaign_id=world.campaign.id, path=str(tmp_path / "s.mp4"), sha256=SRC_S)
    src_t = Source(campaign_id=world.campaign.id, path=str(tmp_path / "t.mp4"), sha256=SRC_T)
    db.save_source(world.env.conn, src_s)
    db.save_source(world.env.conn, src_t)

    clip.run(world.env.conn, world.env.cfg, src_s, world.campaign)
    known_for_s = set(pipe.options[-1]["known_phashes"])
    assert {h_t1, h_t2, h_empty} <= known_for_s
    assert h_s1 not in known_for_s and h_s2 not in known_for_s
    assert h_unposted not in known_for_s

    clip.run(world.env.conn, world.env.cfg, src_t, world.campaign)
    known_for_t = set(pipe.options[-1]["known_phashes"])
    assert {h_s1, h_s2, h_empty} <= known_for_t
    assert h_t1 not in known_for_t and h_t2 not in known_for_t
    assert h_unposted not in known_for_t


def test_rule3_clip_job_for_new_source_gets_all_earlier_hashes(world, tmp_path, monkeypatch):
    """Unchanged behaviour for a brand-new source V with no earlier clips: all hashes are sent."""
    from autoclip import clip, db
    from autoclip.types import Source

    h_s = "aaaa333333333333"
    h_t = "bbbb333333333333"
    _posted_clip(world, "s1", source_sha256=SRC_S, phash=h_s, status="posted")
    _posted_clip(world, "t1", source_sha256=SRC_T, phash=h_t, status="posted")
    world.add_clip("u1", source_sha256=SRC_T, phash="cccc333333333333", status="ready")  # never posted

    pipe = FakePipeline(tmp_path, _dummy_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    src_v = Source(campaign_id=world.campaign.id, path=str(tmp_path / "v.mp4"), sha256=SRC_V)
    db.save_source(world.env.conn, src_v)
    clip.run(world.env.conn, world.env.cfg, src_v, world.campaign)

    assert set(pipe.options[-1]["known_phashes"]) == {h_s, h_t}


def test_rule3_shared_hash_between_s_and_t_is_kept_for_source_s_job(world, tmp_path, monkeypatch):
    """If both S and T have a clip with hash H, a job for S still receives H because T owns a clip with H."""
    from autoclip import clip, db
    from autoclip.types import Source

    world.add_campaign("cr-prev", "Earlier Podcast Campaign")
    h_only_s = "aaaa444444444444"
    h_shared = "dddd444444444444"
    _posted_clip(world, "s-only", source_sha256=SRC_S, phash=h_only_s, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "s-shared", source_sha256=SRC_S, phash=h_shared, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "t-shared", source_sha256=SRC_T, phash=h_shared, status="posted", campaign_id="cr-prev")

    pipe = FakePipeline(tmp_path, _dummy_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    src_s = Source(campaign_id=world.campaign.id, path=str(tmp_path / "s.mp4"), sha256=SRC_S)
    db.save_source(world.env.conn, src_s)
    clip.run(world.env.conn, world.env.cfg, src_s, world.campaign)

    known = set(pipe.options[-1]["known_phashes"])
    assert h_shared in known
    assert h_only_s not in known


def test_rule3_known_phashes_filters_by_source_sha256_column(world, tmp_path, monkeypatch):
    """Clips from S are excluded by the clips.source_sha256 column even if JSON omits source_sha256."""
    from autoclip import clip, db
    from autoclip.types import Source

    world.add_campaign("cr-prev", "Earlier Podcast Campaign")
    h_s = "aaaa555555555555"
    h_t = "bbbb555555555555"
    _posted_clip(world, "s-col", source_sha256=SRC_S, json_source_sha256="", phash=h_s,
                   status="posted", campaign_id="cr-prev")
    _posted_clip(world, "t-col", source_sha256=SRC_T, json_source_sha256=SRC_S, phash=h_t,
                   status="posted", campaign_id="cr-prev")

    pipe = FakePipeline(tmp_path, _dummy_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    src_s = Source(campaign_id=world.campaign.id, path=str(tmp_path / "s.mp4"), sha256=SRC_S)
    db.save_source(world.env.conn, src_s)
    clip.run(world.env.conn, world.env.cfg, src_s, world.campaign)

    known = set(pipe.options[-1]["known_phashes"])
    assert h_t in known and h_s not in known


def test_rule3_no_source_id_sends_all_known_phashes_as_today(world, tmp_path, monkeypatch):
    """Rule 3: with no source id (build_options without source, or clip.run with empty sha256), all are sent."""
    from autoclip import clip
    from autoclip.types import Source

    world.add_campaign("cr-prev", "Earlier Podcast Campaign")
    h_s = "aaaa666666666666"
    h_t = "bbbb666666666666"
    h_empty = "eeee666666666666"
    _posted_clip(world, "s1", source_sha256=SRC_S, phash=h_s, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "t1", source_sha256=SRC_T, phash=h_t, status="posted", campaign_id="cr-prev")
    _posted_clip(world, "e1", source_sha256="", phash=h_empty, status="posted", campaign_id="cr-prev")
    world.add_clip("u1", source_sha256=SRC_T, phash="cccc666666666666", status="ready", campaign_id="cr-prev")

    # Direct build_options call with no source id
    opts = clip.build_options(world.env.conn, world.env.cfg, world.campaign)
    assert set(opts["known_phashes"]) == {h_s, h_t, h_empty}

    # clip.run with an empty source sha256 must also send all hashes (including empty-source clips)
    pipe = FakePipeline(tmp_path, _dummy_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)
    src_empty = Source(campaign_id=world.campaign.id, path=str(tmp_path / "nosha.mp4"), sha256="")
    clip.run(world.env.conn, world.env.cfg, src_empty, world.campaign)
    assert set(pipe.options[-1]["known_phashes"]) == {h_s, h_t, h_empty}


# ================================================================================================================
# Rule 4: Read-only scans do not mark, counters and reason text unchanged, full pipeline round trip
# ================================================================================================================
@pytest.mark.parametrize("case, b_sha, b_segs, b_key", [
    ("overlap_same_source", SRC_S, SEG_B_OVERLAP, True),
    ("different_source", SRC_T, SEG_B_DISJOINT, True),
    ("missing_segments", SRC_S, None, False),
], ids=["overlap_same_source", "different_source", "missing_segments"])
def test_rule4_read_only_scan_counts_duplicate_and_never_marks_excluded(world, case, b_sha, b_segs, b_key):
    """Rule 4: scan_clips(..., mark=False) counts the duplicate and leaves the clips table untouched."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=b_sha, phash=HASH_POD,
                       segments=b_segs, include_segments_key=b_key)

    before = world.clips_snapshot()
    cands, stats = world.scan("ig1", mark=False)
    assert cands == []
    assert stats["ready"] == 0
    assert stats["duplicate"] == 1
    assert world.clips_snapshot() == before, f"mark=False must not mutate clips ({case})"
    assert world.clip_status(b) == "ready"


def test_rule4_remote_tick_does_not_mark_same_source_overlap_duplicate(world):
    """Rule 4: remote.tick() plans skip for an overlapping duplicate without marking the clip excluded."""
    a = world.add_clip("a", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_A)
    world.add_post(a, account_id="ig1", platform="instagram", status="published")
    b = world.add_clip("b", source_sha256=SRC_S, phash=HASH_POD, segments=SEG_B_OVERLAP)

    before = world.clips_snapshot()
    for minutes in (0, 5):
        plan = plan_of(world.tick(now=NOW + timedelta(minutes=minutes)))
        assert plan["ig1"]["action"] == "skip"
        assert "no eligible clip" in plan["ig1"]["reason"], plan["ig1"]
        assert chr(0x2014) not in plan["ig1"]["reason"]
    assert world.clips_snapshot() == before
    assert world.clip_status(b) == "ready"


def test_rule4_no_clip_reason_duplicate_wording_unchanged_and_no_em_dash(world, loop):
    stats = {"ready": 0, "other_niche": 0, "no_layer": 0, "duplicate": 2}
    text = loop.no_clip_reason(world.acct("ig1"), stats)
    assert "2" in text and "duplicate" in text.lower(), text
    assert chr(0x2014) not in text


def test_end_to_end_clip_run_to_posting_scan_allows_second_moment_and_excludes_overlap(world, tmp_path, monkeypatch):
    """Full round trip: clip.run saves segments from render.json, posting clip A allows B and excludes C."""
    from autoclip import clip, db
    from autoclip.types import Source

    def make_outputs(job: Path, _source):
        specs = [
            ("clip0.mp4", 90.0, SEG_A),
            ("clip1.mp4", 85.0, SEG_B_DISJOINT),
            ("clip2.mp4", 80.0, SEG_B_OVERLAP),
        ]
        out = []
        for idx, (fname, score, segs) in enumerate(specs):
            mp4 = job / fname
            mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
            out.append({
                "clip": idx, "path": str(mp4), "duration": 35.0, "score": score,
                "best_platform": "instagram", "originality": ["context_card"],
                "caption_preset": "bold", "card_style": "a", "phash": HASH_POD,
                "segments": segs,
            })
        return out

    pipe = FakePipeline(tmp_path, make_outputs)
    monkeypatch.setattr(clip, "_run_pipeline", pipe)

    src_path = tmp_path / "podcast-ep.mp4"
    src_path.write_bytes(b"PODCAST")
    src = Source(campaign_id=world.campaign.id, path=str(src_path), sha256=SRC_S)
    db.save_source(world.env.conn, src)

    records = sorted(clip.run(world.env.conn, world.env.cfg, src, world.campaign),
                     key=lambda r: r.score, reverse=True)
    rec_a, rec_b, rec_c = records

    # Post clip A on Instagram
    world.add_post(rec_a.id, account_id="ig1", platform="instagram", status="published")

    # Scan with mark=True: B (disjoint) is offered and stays ready; C (overlap 0.53) is excluded
    cands, stats = world.scan("ig1", mark=True)
    assert cand_ids(cands) == [rec_b.id]
    assert stats["ready"] == 1
    assert stats["duplicate"] == 1
    assert world.clip_status(rec_b.id) == "ready"
    assert world.clip_status(rec_c.id) == "excluded"
