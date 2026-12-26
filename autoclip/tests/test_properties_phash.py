"""Property tests for perceptual-hash distance, same-source moments, and known_phashes (ROUND-SPEC.md).

Covers catalogue items H1, H2, H3, M1, M2, M3, M4, M5, and K1.
Written against ROUND-SPEC.md and spec-ph-ops.md without reading autoclip/src.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile

from hypothesis import assume, given, settings, strategies as st

from autoclip import clip, config, db, loop
from autoclip.types import Campaign, Source
from conftest import iso, make_campaign

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
FAR_END = iso(NOW + timedelta(days=25))
ACTIVE_PLATFORMS = {"instagram", "youtube"}
HEX_CHARS = frozenset("0123456789abcdefABCDEF")

SRC_S = "a" * 64
SRC_T = "b" * 64
SRC_U = "c" * 64
UNIT = 0.125  # 1/8 s: exact in IEEE-754 binary floating point


def _is_hex(s: str) -> bool:
    return bool(s) and all(ch in HEX_CHARS for ch in s)


def _window_total(segments: list[dict] | None) -> float:
    if not segments:
        return 0.0
    return sum(max(0.0, float(w["end"]) - float(w["start"])) for w in segments)


def _window_overlap(segs_a: list[dict] | None, segs_b: list[dict] | None) -> float:
    if not segs_a or not segs_b:
        return 0.0
    total = 0.0
    for wa in segs_a:
        sa, ea = float(wa["start"]), float(wa["end"])
        if ea <= sa:
            continue
        for wb in segs_b:
            sb, eb = float(wb["start"]), float(wb["end"])
            if eb <= sb:
                continue
            ov = min(ea, eb) - max(sa, sb)
            if ov > 0.0:
                total += ov
    return total


def _cand_ids(cands) -> list[str]:
    out: list[str] = []
    for item in cands:
        seq = item if isinstance(item, (tuple, list)) else (item,)
        rec = next(x for x in seq if hasattr(x, "campaign_id") and hasattr(x, "id"))
        out.append(str(rec.id))
    return out


class _ScanWorld:
    def __init__(self, root: Path, cfg, conn, campaign: Campaign) -> None:
        self.root = root
        self.cfg = cfg
        self.conn = conn
        self.campaign = campaign
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def acct(self, account_id: str):
        return next(a for a in self.cfg.accounts if a.id == account_id)

    def add_clip(
        self,
        name: str,
        *,
        source_sha256: str | None = SRC_S,
        json_source_sha256: str | None = None,
        phash: str | None = "0" * 16,
        segments: list[dict] | None = None,
        include_segments_key: bool = True,
        status: str = "ready",
        platform: str = "instagram",
        score: float = 80.0,
        originality: list[str] | None = None,
        create_file: bool = True,
    ) -> str:
        n = self._next()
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
                (source_sha256, self.campaign.id, str(src_path), iso(NOW - timedelta(days=5))),
            )
        payload: dict = {
            "id": clip_id,
            "campaign_id": self.campaign.id,
            "path": str(mp4),
            "duration_s": 30.0,
            "score": float(score),
            "best_platform": platform,
            "originality": ["context_card"] if originality is None else list(originality),
            "caption_preset": "bold",
            "card_style": "a",
            # A distinct hook line per clip (an account never repeats a hook it already posted).
            "caption_text": f"He quit a six figure job for this one idea number{n} variant{n}",
            "hashtags": ["#podcast", "#startup", "#founder", "#entrepreneur"],
            "title": "He quit a six figure job",
        }
        if phash is not None:
            payload["phash"] = phash
        if json_source_sha256 is not None:
            payload["source_sha256"] = json_source_sha256
        elif source_sha256 is not None:
            payload["source_sha256"] = source_sha256
        if include_segments_key and segments is not None:
            payload["segments"] = list(segments)
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                clip_id,
                self.campaign.id,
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

    def add_post(
        self,
        clip_id: str,
        *,
        account_id: str = "ig1",
        platform: str = "instagram",
        status: str = "published",
        hours_ago: float = 24.0,
    ) -> int:
        n = self._next()
        when = NOW - timedelta(hours=hours_ago)
        url = f"https://www.instagram.com/reel/P{n}/" if status == "published" else None
        cur = self.conn.execute(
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
        self.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (clip_id,))
        self.conn.commit()
        return int(cur.lastrowid)

    def clip_status(self, clip_id: str) -> str:
        return self.conn.execute("SELECT status FROM clips WHERE id=?", (clip_id,)).fetchone()[0]


@contextmanager
def _make_scan_world():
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
            camp = make_campaign(
                id="cr-pod",
                url="https://www.contentrewards.example/c/cr-pod",
                title="Clip the Daily Podcast",
                platforms=["instagram", "youtube"],
                cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                ends_at=FAR_END,
            )
            db.save_campaign(conn, camp, status="joined")
            yield _ScanWorld(root, cfg, conn, camp)
        finally:
            conn.close()


# ----------------------------------------------------------------------------------------------------------
# Strategies
# ----------------------------------------------------------------------------------------------------------
@st.composite
def _hex64_st(draw) -> str:
    val = draw(st.integers(min_value=0, max_value=(1 << 64) - 1))
    raw = f"{val:016x}"
    if draw(st.booleans()):
        return raw
    mask = draw(st.integers(min_value=0, max_value=(1 << 16) - 1))
    return "".join(ch.upper() if (mask >> idx) & 1 else ch for idx, ch in enumerate(raw))


@st.composite
def _hex64_pair_at_distance(draw, min_dist: int, max_dist: int) -> tuple[str, str]:
    base = draw(st.integers(min_value=0, max_value=(1 << 64) - 1))
    dist = draw(st.integers(min_value=min_dist, max_value=max_dist))
    bits = draw(st.lists(st.integers(min_value=0, max_value=63), unique=True, min_size=dist, max_size=dist))
    other = base
    for b in bits:
        other ^= 1 << b
    h1 = f"{base:016x}"
    h2 = f"{other:016x}"
    if draw(st.booleans()):
        h2 = h2.upper()
    return h1, h2


_ADVERSARIAL_STRINGS = st.sampled_from(
    [
        "",
        "0",
        "00",
        "0" * 16,
        "f" * 16,
        "0" * 32,
        " 000000000000000",
        "000000000000000 ",
        "+000000000000000",
        "-000000000000001",
        "0x00000000000000",
        "0000_0000_0000_0",
        "\u0660" * 16,
        "\uff10" * 16,
        "zzzzzzzzzzzzzzzz",
        "\x00" * 16,
    ]
)

_ANY_HASH_STRING = st.one_of(st.text(max_size=40), _hex64_st(), _ADVERSARIAL_STRINGS)


@st.composite
def _h3_pair_st(draw) -> tuple[str, str]:
    kind = draw(st.sampled_from(["empty", "unequal_len", "non_hex_general", "corrupted_hex"]))
    if kind == "empty":
        other = draw(_ANY_HASH_STRING)
        return ("", other) if draw(st.booleans()) else (other, "")
    if kind == "unequal_len":
        a = draw(_ANY_HASH_STRING)
        b = draw(_ANY_HASH_STRING)
        assume(len(a) != len(b))
        return a, b
    if kind == "non_hex_general":
        n = draw(st.integers(min_value=1, max_value=20))
        a = draw(st.text(min_size=n, max_size=n))
        b = draw(st.text(min_size=n, max_size=n))
        assume(a != b and (not _is_hex(a) or not _is_hex(b)))
        return a, b
    # Generative corruption: start from a valid hex string and replace 1..2 chars with non-hex chars.
    n = draw(st.integers(min_value=1, max_value=16))
    base = draw(st.text(alphabet="0123456789abcdefABCDEF", min_size=n, max_size=n))
    chars = list(base)
    non_hex_char = st.one_of(
        st.sampled_from([" ", "+", "-", "_", "x", "z", "\t", "\n", "\u0660"]),
        st.characters().filter(lambda c: c not in HEX_CHARS),
    )
    idxs = draw(st.lists(st.integers(min_value=0, max_value=n - 1), unique=True, min_size=1, max_size=min(2, n)))
    for i in idxs:
        chars[i] = draw(non_hex_char)
    corrupted = "".join(chars)
    assume(corrupted != base and not _is_hex(corrupted))
    return (corrupted, base) if draw(st.booleans()) else (base, corrupted)


def _split_positive(draw, total: int, parts: int) -> list[int]:
    """Split integer `total >= parts` into `parts` positive integers."""
    if parts == 1:
        return [total]
    cuts = sorted(draw(st.lists(st.integers(1, total - 1), unique=True, min_size=parts - 1, max_size=parts - 1)))
    pts = [0, *cuts, total]
    return [pts[i + 1] - pts[i] for i in range(parts)]


@st.composite
def _segment_pair_around_threshold_st(draw) -> tuple[list[dict], list[dict]]:
    """Generate two segment lists (1..4 disjoint positive windows each) with overlaps concentrated around 0.2."""
    n_a = draw(st.integers(min_value=1, max_value=4))
    n_b = draw(st.integers(min_value=1, max_value=4))
    short_units = draw(
        st.one_of(
            st.sampled_from([5, 10, 15, 20, 25, 40, 50, 100]),
            st.integers(min_value=max(n_a, n_b, 4), max_value=120),
        )
    )
    short_units = max(short_units, n_a, n_b)
    long_units = short_units + draw(st.integers(min_value=0, max_value=80))

    fifth = short_units // 5
    ov_units = draw(
        st.one_of(
            st.just(0),
            st.just(fifth),
            st.integers(min_value=max(0, fifth - 2), max_value=min(short_units, fifth + 2)),
            st.integers(min_value=0, max_value=short_units),
        )
    )

    a_is_shorter = draw(st.booleans())
    len_a_u = short_units if a_is_shorter else long_units
    len_b_u = long_units if a_is_shorter else short_units

    # Ensure A-only and B-only remainders can accommodate the requested window counts.
    if ov_units == 0:
        a_parts = _split_positive(draw, len_a_u, n_a)
        b_parts = _split_positive(draw, len_b_u, n_b)
        shared_parts: list[int] = []
    else:
        max_shared = min(n_a, n_b, ov_units)
        min_shared = 1
        if len_a_u == ov_units:
            min_shared = max(min_shared, n_a)
        if len_b_u == ov_units:
            min_shared = max(min_shared, n_b)
        if min_shared > max_shared:
            n_a = min(n_a, ov_units) if len_a_u == ov_units else n_a
            n_b = min(n_b, ov_units) if len_b_u == ov_units else n_b
            min_shared = max(1, n_a if len_a_u == ov_units else 1, n_b if len_b_u == ov_units else 1)
            max_shared = min(n_a, n_b, ov_units)
        n_shared = draw(st.integers(min_value=min_shared, max_value=max_shared))
        rem_a = len_a_u - ov_units
        rem_b = len_b_u - ov_units
        extra_a = 0 if rem_a == 0 else min(n_a - n_shared, rem_a)
        extra_b = 0 if rem_b == 0 else min(n_b - n_shared, rem_b)
        if rem_a > 0 and extra_a == 0:
            n_shared = min(n_shared, max(1, n_a - 1))
            extra_a = 1
        if rem_b > 0 and extra_b == 0:
            n_shared = min(n_shared, max(1, n_b - 1))
            extra_b = 1
            if rem_a > 0 and extra_a == 0:
                extra_a = 1
        shared_parts = _split_positive(draw, ov_units, n_shared)
        a_parts = _split_positive(draw, rem_a, extra_a) if rem_a > 0 else []
        b_parts = _split_positive(draw, rem_b, extra_b) if rem_b > 0 else []

    cursor = draw(st.integers(min_value=0, max_value=80))
    segs_a: list[dict] = []
    segs_b: list[dict] = []
    tagged = [("ab", d) for d in shared_parts] + [("a", d) for d in a_parts] + [("b", d) for d in b_parts]
    tagged = draw(st.permutations(tagged))
    for owner, dur in tagged:
        gap = draw(st.integers(min_value=0, max_value=20))
        cursor += gap
        w = {"start": cursor * UNIT, "end": (cursor + dur) * UNIT}
        if owner in ("ab", "a"):
            segs_a.append(dict(w))
        if owner in ("ab", "b"):
            segs_b.append(dict(w))
        cursor += dur

    segs_a = draw(st.permutations(segs_a))
    segs_b = draw(st.permutations(segs_b))
    return list(segs_a), list(segs_b)


@st.composite
def _optional_segments_st(draw) -> tuple[list[dict] | None, bool]:
    """Return (segments, include_segments_key) covering missing, empty, zero-length, and 1..4 windows."""
    kind = draw(st.sampled_from(["omitted", "empty", "zero_len", "valid"]))
    if kind == "omitted":
        return None, False
    if kind == "empty":
        return [], True
    if kind == "zero_len":
        pos = draw(st.integers(min_value=0, max_value=100)) * UNIT
        return [{"start": pos, "end": pos}], True
    n = draw(st.integers(min_value=1, max_value=4))
    cursor = draw(st.integers(min_value=0, max_value=50))
    segs: list[dict] = []
    for _ in range(n):
        cursor += draw(st.integers(min_value=0, max_value=20))
        dur = draw(st.integers(min_value=1, max_value=40))
        segs.append({"start": cursor * UNIT, "end": (cursor + dur) * UNIT})
        cursor += dur
    return list(draw(st.permutations(segs))), True


# ==========================================================================================================
# H1, H2, H3: Hash distance
# ==========================================================================================================
@settings(max_examples=150, deadline=None, derandomize=True)
@given(a=_ANY_HASH_STRING, b=_ANY_HASH_STRING)
def test_H1_total(a: str, b: str) -> None:
    d = loop._hamming(a, b)
    assert isinstance(d, int) and not isinstance(d, bool)


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    non_empty=st.text(min_size=1, max_size=40),
    any_a=_ANY_HASH_STRING,
    any_b=_ANY_HASH_STRING,
    close_pair=_hex64_pair_at_distance(0, 12),
    h3=_hex64_st(),
)
def test_H2_metric(
    non_empty: str,
    any_a: str,
    any_b: str,
    close_pair: tuple[str, str],
    h3: str,
) -> None:
    # Equal non-empty strings give 0.
    assert loop._hamming(non_empty, non_empty) == 0

    # Symmetric on arbitrary strings and on valid 64-bit hex hashes.
    assert loop._hamming(any_a, any_b) == loop._hamming(any_b, any_a)

    h1, h2 = close_pair
    d12 = loop._hamming(h1, h2)
    d21 = loop._hamming(h2, h1)
    d23 = loop._hamming(h2, h3)
    d13 = loop._hamming(h1, h3)

    assert d12 == d21
    assert 0 <= d12 <= 64
    assert 0 <= d23 <= 64
    assert 0 <= d13 <= 64
    assert d12 == (int(h1, 16) ^ int(h2, 16)).bit_count()
    assert d13 <= d12 + d23


@settings(max_examples=150, deadline=None, derandomize=True)
@given(pair=_h3_pair_st())
def test_H3_empty_unequal_or_non_hex_above_max_distance(pair: tuple[str, str]) -> None:
    a, b = pair
    assert loop._hamming(a, b) > loop.PHASH_MAX_DISTANCE


# ==========================================================================================================
# M1, M2, M3, M4, M5: Same-source moments rule in the posting scan
# ==========================================================================================================
@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    seg_pair=_segment_pair_around_threshold_st(),
    hashes=_hex64_pair_at_distance(0, loop.PHASH_MAX_DISTANCE),
    platform=st.sampled_from(["instagram", "youtube"]),
    scale=st.sampled_from([0.5, 1.0, 2.0, 4.0]),
    shift_units=st.integers(min_value=0, max_value=200),
)
def test_M1_overlap_share_symmetry_and_invariance(
    seg_pair: tuple[list[dict], list[dict]],
    hashes: tuple[str, str],
    platform: str,
    scale: float,
    shift_units: int,
) -> None:
    segs_a, segs_b = seg_pair
    h_a, h_b = hashes
    acct_id = "ig1" if platform == "instagram" else "yt1"

    # World 1: A posted, B ready.
    with _make_scan_world() as w1:
        a1 = w1.add_clip("a", source_sha256=SRC_S, phash=h_a, segments=segs_a, platform=platform)
        w1.add_post(a1, account_id=acct_id, platform=platform, status="published")
        b1 = w1.add_clip("b", source_sha256=SRC_S, phash=h_b, segments=segs_b, platform=platform)
        cands_ab, stats_ab = loop.scan_clips(w1.conn, w1.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        allowed_ab = b1 in _cand_ids(cands_ab)

    # World 2: swap roles (B posted, A ready).
    with _make_scan_world() as w2:
        b2 = w2.add_clip("b", source_sha256=SRC_S, phash=h_b, segments=segs_b, platform=platform)
        w2.add_post(b2, account_id=acct_id, platform=platform, status="published")
        a2 = w2.add_clip("a", source_sha256=SRC_S, phash=h_a, segments=segs_a, platform=platform)
        cands_ba, stats_ba = loop.scan_clips(w2.conn, w2.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        allowed_ba = a2 in _cand_ids(cands_ba)

    assert allowed_ab == allowed_ba
    assert stats_ab["duplicate"] == stats_ba["duplicate"]

    # World 3: canonical single-window pair with the exact same (overlap / shorter_len), scaled and shifted.
    len_a = _window_total(segs_a)
    len_b = _window_total(segs_b)
    ov = _window_overlap(segs_a, segs_b)
    short_len = min(len_a, len_b)
    long_len = max(len_a, len_b)
    shift = shift_units * UNIT
    canon_short = [{"start": shift, "end": shift + scale * short_len}]
    canon_long = [
        {
            "start": shift + scale * (short_len - ov),
            "end": shift + scale * (short_len - ov + long_len),
        }
    ]
    with _make_scan_world() as w3:
        c_post = w3.add_clip("cp", source_sha256=SRC_S, phash=h_a, segments=canon_short, platform=platform)
        w3.add_post(c_post, account_id=acct_id, platform=platform, status="published")
        c_ready = w3.add_clip("cr", source_sha256=SRC_S, phash=h_b, segments=canon_long, platform=platform)
        cands_canon, stats_canon = loop.scan_clips(
            w3.conn, w3.acct(acct_id), NOW, None, set(ACTIVE_PLATFORMS), mark=False
        )
        allowed_canon = c_ready in _cand_ids(cands_canon)

    assert allowed_ab == allowed_canon
    assert stats_ab["duplicate"] == stats_canon["duplicate"]


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    hashes=_hex64_pair_at_distance(0, loop.PHASH_MAX_DISTANCE),
    src_a=st.sampled_from([None, "", SRC_S, SRC_T]),
    src_b=st.sampled_from([None, "", SRC_S, SRC_T]),
    json_src_a=st.sampled_from([None, "", SRC_S, SRC_T]),
    json_src_b=st.sampled_from([None, "", SRC_S, SRC_T]),
    seg_case=st.sampled_from(["both_valid", "a_missing", "b_missing", "both_missing"]),
    valid_pair=_segment_pair_around_threshold_st(),
    missing_a=_optional_segments_st(),
    missing_b=_optional_segments_st(),
    post_status=st.sampled_from(["published", "unknown", "pending", "lost"]),
    post_acct=st.sampled_from(["ig1", "ig2"]),
    mark=st.booleans(),
)
def test_M2_safety(
    hashes: tuple[str, str],
    src_a: str | None,
    src_b: str | None,
    json_src_a: str | None,
    json_src_b: str | None,
    seg_case: str,
    valid_pair: tuple[list[dict], list[dict]],
    missing_a: tuple[list[dict] | None, bool],
    missing_b: tuple[list[dict] | None, bool],
    post_status: str,
    post_acct: str,
    mark: bool,
) -> None:
    h_a, h_b = hashes
    if seg_case == "both_valid":
        segs_a, key_a = valid_pair[0], True
        segs_b, key_b = valid_pair[1], True
    elif seg_case == "a_missing":
        segs_a, key_a = (None, False) if missing_a[0] else missing_a
        segs_b, key_b = valid_pair[1], True
    elif seg_case == "b_missing":
        segs_a, key_a = valid_pair[0], True
        segs_b, key_b = (None, False) if missing_b[0] else missing_b
    else:
        segs_a, key_a = missing_a
        segs_b, key_b = missing_b

    len_a = _window_total(segs_a if key_a else None)
    len_b = _window_total(segs_b if key_b else None)
    same_nonempty_src = bool(src_a) and bool(src_b) and (src_a == src_b)
    both_nonempty_segs = len_a > 0.0 and len_b > 0.0
    in_exempt_set = (
        same_nonempty_src
        and both_nonempty_segs
        and (_window_overlap(segs_a, segs_b) / min(len_a, len_b) <= loop.PHASH_SAME_SOURCE_MAX_OVERLAP)
    )

    with _make_scan_world() as w:
        a = w.add_clip(
            "a",
            source_sha256=src_a,
            json_source_sha256=json_src_a,
            phash=h_a,
            segments=segs_a,
            include_segments_key=key_a,
            platform="instagram",
        )
        w.add_post(a, account_id=post_acct, platform="instagram", status=post_status)
        b = w.add_clip(
            "b",
            source_sha256=src_b,
            json_source_sha256=json_src_b,
            phash=h_b,
            segments=segs_b,
            include_segments_key=key_b,
            platform="instagram",
        )
        cands, stats = loop.scan_clips(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE_PLATFORMS), mark=mark)
        let_through = b in _cand_ids(cands)

        if let_through:
            assert in_exempt_set
        if not in_exempt_set:
            assert not let_through
            assert stats["duplicate"] == 1
            if mark:
                assert w.clip_status(b) == "excluded"


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    len_a_u=st.integers(min_value=5, max_value=120),
    len_b_u=st.integers(min_value=5, max_value=120),
    frac1=st.integers(min_value=0, max_value=100),
    frac2=st.integers(min_value=0, max_value=100),
    split_a=st.integers(min_value=1, max_value=3),
    hashes=_hex64_pair_at_distance(0, 8),
    src_a=st.sampled_from(["", SRC_S]),
    src_b=st.sampled_from(["", SRC_S, SRC_T]),
)
def test_M3_monotone(
    len_a_u: int,
    len_b_u: int,
    frac1: int,
    frac2: int,
    split_a: int,
    hashes: tuple[str, str],
    src_a: str,
    src_b: str,
) -> None:
    short_u = min(len_a_u, len_b_u)
    ov1_u = (short_u * min(frac1, frac2)) // 100
    ov2_u = (short_u * max(frac1, frac2)) // 100
    assert ov1_u <= ov2_u

    # Split A's contiguous [0, len_a_u * UNIT] into 1..3 adjacent sub-windows of fixed total length len_a_u * UNIT.
    n_a = min(split_a, len_a_u)
    step = len_a_u // n_a
    segs_a: list[dict] = []
    pos = 0
    for idx in range(n_a):
        end = len_a_u if idx == n_a - 1 else pos + step
        segs_a.append({"start": pos * UNIT, "end": end * UNIT})
        pos = end

    # Slide B (fixed length len_b_u * UNIT) closer to A so overlap grows from ov1_u * UNIT to ov2_u * UNIT.
    segs_b1 = [{"start": (len_a_u - ov1_u) * UNIT, "end": (len_a_u - ov1_u + len_b_u) * UNIT}]
    segs_b2 = [{"start": (len_a_u - ov2_u) * UNIT, "end": (len_a_u - ov2_u + len_b_u) * UNIT}]
    assert _window_overlap(segs_a, segs_b2) >= _window_overlap(segs_a, segs_b1)

    h_a, h_b = hashes

    def _is_dup(segs_b: list[dict]) -> bool:
        with _make_scan_world() as w:
            a = w.add_clip("a", source_sha256=src_a, phash=h_a, segments=segs_a)
            w.add_post(a, account_id="ig1", platform="instagram", status="published")
            b = w.add_clip("b", source_sha256=src_b, phash=h_b, segments=segs_b)
            cands, stats = loop.scan_clips(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
            return b not in _cand_ids(cands) and stats["duplicate"] == 1

    dup1 = _is_dup(segs_b1)
    dup2 = _is_dup(segs_b2)
    assert not (dup1 and not dup2)


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    far_hashes=st.one_of(
        _hex64_pair_at_distance(loop.PHASH_MAX_DISTANCE + 1, 64),
        st.tuples(_ANY_HASH_STRING, _ANY_HASH_STRING).filter(
            lambda ab: loop._hamming(ab[0], ab[1]) > loop.PHASH_MAX_DISTANCE
        ),
    ),
    src_a=st.sampled_from([None, "", SRC_S, SRC_T]),
    src_b=st.sampled_from([None, "", SRC_S, SRC_T]),
    segs_a=_optional_segments_st(),
    segs_b=_optional_segments_st(),
    mark=st.booleans(),
)
def test_M4_above_max_distance_never_duplicate(
    far_hashes: tuple[str, str],
    src_a: str | None,
    src_b: str | None,
    segs_a: tuple[list[dict] | None, bool],
    segs_b: tuple[list[dict] | None, bool],
    mark: bool,
) -> None:
    h_a, h_b = far_hashes
    assert loop._hamming(h_a, h_b) > loop.PHASH_MAX_DISTANCE

    with _make_scan_world() as w:
        a = w.add_clip(
            "a",
            source_sha256=src_a,
            phash=h_a,
            segments=segs_a[0],
            include_segments_key=segs_a[1],
        )
        w.add_post(a, account_id="ig1", platform="instagram", status="published")
        b = w.add_clip(
            "b",
            source_sha256=src_b,
            phash=h_b,
            segments=segs_b[0],
            include_segments_key=segs_b[1],
        )
        cands, stats = loop.scan_clips(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE_PLATFORMS), mark=mark)
        assert b in _cand_ids(cands)
        assert stats["duplicate"] == 0
        assert w.clip_status(b) == "ready"


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    posted_specs=st.lists(
        st.tuples(
            st.sampled_from(["", SRC_S, SRC_T]),
            _hex64_st(),
            _optional_segments_st(),
            st.sampled_from(["published", "unknown", "pending", "lost", "failed_safe"]),
        ),
        min_size=0,
        max_size=3,
    ),
    clip_specs=st.lists(
        st.tuples(
            st.sampled_from(["", SRC_S, SRC_T]),
            st.one_of(_hex64_st(), st.just("")),
            _optional_segments_st(),
            st.sampled_from(["ready", "excluded", "failed"]),
            st.sampled_from([[], ["context_card"], ["storyline_edit", "context_card"]]),
            st.booleans(),
        ),
        min_size=1,
        max_size=5,
    ),
)
def test_M5_read_only_scans_never_mutate(
    posted_specs: list[tuple],
    clip_specs: list[tuple],
) -> None:
    with _make_scan_world() as w:
        base_hash: str | None = None
        for idx, (src, ph, (segs, has_key), pst) in enumerate(posted_specs):
            if base_hash is None:
                base_hash = ph
            cid = w.add_clip(
                f"p{idx}",
                source_sha256=src,
                phash=ph,
                segments=segs,
                include_segments_key=has_key,
            )
            w.add_post(cid, account_id="ig1", platform="instagram", status=pst, hours_ago=48.0 + idx * 12.0)

        for idx, (src, ph, (segs, has_key), st_val, orig, reuse_posted_hash) in enumerate(clip_specs):
            use_ph = base_hash if (reuse_posted_hash and base_hash is not None) else ph
            w.add_clip(
                f"r{idx}",
                source_sha256=src,
                phash=use_ph,
                segments=segs,
                include_segments_key=has_key,
                status=st_val,
                originality=orig,
            )

        clips_before = [tuple(r) for r in w.conn.execute("SELECT * FROM clips ORDER BY id").fetchall()]
        posts_before = [tuple(r) for r in w.conn.execute("SELECT * FROM posts ORDER BY id").fetchall()]

        loop.scan_clips(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        loop.pick_clip(w.conn, w.acct("ig1"), NOW, None, set(ACTIVE_PLATFORMS), mark=False)
        loop.post_stage(w.conn, w.cfg, now=NOW, account_id="ig1", dry_run=True)
        loop.plan_posts(w.conn, w.cfg, now=NOW)

        clips_after = [tuple(r) for r in w.conn.execute("SELECT * FROM clips ORDER BY id").fetchall()]
        posts_after = [tuple(r) for r in w.conn.execute("SELECT * FROM posts ORDER BY id").fetchall()]

        assert clips_after == clips_before
        assert posts_after == posts_before


# ==========================================================================================================
# K1: known_phashes set equation
# ==========================================================================================================
_HASH_POOL = [
    "0000000000000000",
    "1111111111111111",
    "2222222222222222",
    "3333333333333333",
    "4444444444444444",
    "",
]


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    rows=st.lists(
        st.tuples(
            st.sampled_from(["", SRC_S, SRC_T, SRC_U]),
            st.sampled_from(["", SRC_S, SRC_T]),
            st.sampled_from(_HASH_POOL),
            st.sampled_from(["ready", "posted", "excluded", "failed"]),
            st.sampled_from(["none", "published", "unknown", "pending", "lost", "failed", "failed_safe"]),
        ),
        min_size=0,
        max_size=8,
    ),
    job_src=st.sampled_from([None, "", SRC_S, SRC_T, SRC_U, "d" * 64]),
)
def test_K1_known_phashes_set_equation(
    rows: list[tuple[str, str, str, str, str]],
    job_src: str | None,
) -> None:
    with _make_scan_world() as w:
        for idx, (col_src, json_src, ph, st_val, post_st) in enumerate(rows):
            cid = w.add_clip(
                f"k{idx}",
                source_sha256=col_src,
                json_source_sha256=json_src,
                phash=ph,
                status=st_val,
            )
            if post_st != "none":
                w.add_post(cid, status=post_st)
                w.conn.execute("UPDATE clips SET status=? WHERE id=?", (st_val, cid))
                w.conn.commit()

        if job_src is None:
            opts = clip.build_options(w.conn, w.cfg, w.campaign, None)
        else:
            src_obj = Source(campaign_id=w.campaign.id, path=str(w.root / "job.mp4"), sha256=job_src)
            opts = clip.build_options(w.conn, w.cfg, w.campaign, src_obj)

        known = set(opts["known_phashes"])
        # Only clips with a clip-blocking post row (published, unknown, pending, lost) contribute.
        blocking = {"published", "unknown", "pending", "lost"}
        all_hashes = {ph for (_c, _j, ph, _st, post_st) in rows if ph and post_st in blocking}
        kept_rows = [
            (col_src, json_src, ph, st_val, post_st)
            for (col_src, json_src, ph, st_val, post_st) in rows
            if ph and post_st in blocking and not (job_src and col_src == job_src)
        ]
        expected = {ph for (_c, _j, ph, _st, _p) in kept_rows}

        if not job_src:
            assert known == all_hashes
        else:
            assert known == expected
