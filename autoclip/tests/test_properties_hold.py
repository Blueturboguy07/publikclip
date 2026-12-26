"""Property tests for held-clip retention in the janitor and clip-hold / clip-release CLI (ROUND-SPEC.md).

Covers catalogue items J1, J2, J3, and J4.
Written against ROUND-SPEC.md and spec-hold.md without reading autoclip/src.
"""
from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st

from autoclip import cli, config, db, janitor
from conftest import iso, make_campaign

BASE_TIME = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CREATED = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


class _HoldWorld:
    def __init__(self, root: Path, home: Path, cfg, conn) -> None:
        self.root = root
        self.home = home
        self.cfg = cfg
        self.conn = conn
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def add_campaign(self, cid: str, *, status: str = "joined", ends_at: str | None = None) -> str:
        camp = make_campaign(
            id=cid,
            url=f"https://www.contentrewards.example/c/{cid}",
            title=f"Podcast Campaign {cid}",
            platforms=["instagram", "youtube"],
            cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
            ends_at=ends_at or iso(BASE_TIME + timedelta(days=90)),
        )
        db.save_campaign(self.conn, camp, status=status)
        return cid

    def add_clip(
        self,
        cid: str,
        *,
        clip_id: str | None = None,
        status: str = "ready",
        created_at: datetime = BASE_TIME,
        with_sidecar: bool = True,
    ) -> tuple[str, Path, Path]:
        n = self._next()
        real_id = clip_id or f"clip{n:08d}"
        folder = self.cfg.clips_dir / cid
        folder.mkdir(parents=True, exist_ok=True)
        mp4 = folder / f"{real_id}.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 512)
        sidecar = folder / f"{real_id}.evidence.json"
        if with_sidecar:
            sidecar.write_text(json.dumps({"id": real_id}), encoding="utf-8")
        payload = {
            "id": real_id,
            "campaign_id": cid,
            "path": str(mp4),
            "duration_s": 28.0,
            "score": 82.0,
            "best_platform": "instagram",
            "originality": ["context_card"],
            "phash": f"{n:016x}",
            "caption_text": "He quit a six figure job for this one idea",
            "hashtags": ["#podcast"],
            "title": "Podcast clip",
        }
        self.conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (real_id, cid, "s" * 64, str(mp4), json.dumps(payload), 82.0, status, iso(created_at)),
        )
        self.conn.commit()
        return real_id, mp4, sidecar

    def run_cli(self, *argv: str) -> int:
        sink = io.StringIO()
        with redirect_stdout(sink), redirect_stderr(sink):
            try:
                rc = cli.main(["--home", str(self.home), *argv])
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return 0 if rc is None else int(rc)


@contextmanager
def _make_hold_world():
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
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg = config.load(home)
        cfg.ensure_dirs()
        conn = db.connect(cfg)
        try:
            yield _HoldWorld(root, home, cfg, conn)
        finally:
            conn.close()


def _format_hold_ts(dt: datetime, fmt: str) -> str:
    if fmt == "utc_iso":
        return dt.astimezone(timezone.utc).isoformat()
    if fmt == "z_suffix":
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if fmt == "plus_0530":
        return dt.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()
    if fmt == "minus_0800":
        return dt.astimezone(timezone(timedelta(hours=-8))).isoformat()
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat()


# Offsets concentrated tightly around HOLD_KEEP_H = 72 hours (microseconds, seconds, negative, and far).
_BOUNDARY_DELTAS = st.one_of(
    st.sampled_from(
        [
            timedelta(hours=-24),
            timedelta(microseconds=-1),
            timedelta(0),
            timedelta(microseconds=1),
            timedelta(seconds=1),
            timedelta(hours=janitor.HOLD_KEEP_H) - timedelta(minutes=1),
            timedelta(hours=janitor.HOLD_KEEP_H) - timedelta(seconds=1),
            timedelta(hours=janitor.HOLD_KEEP_H) - timedelta(microseconds=1),
            timedelta(hours=janitor.HOLD_KEEP_H),
            timedelta(hours=janitor.HOLD_KEEP_H) + timedelta(microseconds=1),
            timedelta(hours=janitor.HOLD_KEEP_H) + timedelta(seconds=1),
            timedelta(hours=janitor.HOLD_KEEP_H) + timedelta(minutes=1),
            timedelta(hours=janitor.HOLD_KEEP_H + 1),
        ]
    ),
    st.integers(min_value=-48 * 3600, max_value=200 * 3600).map(lambda s: timedelta(seconds=s)),
    st.integers(min_value=-5_000_000, max_value=5_000_000).map(
        lambda us: timedelta(hours=janitor.HOLD_KEEP_H) + timedelta(microseconds=us)
    ),
)


# ==========================================================================================================
# J1, J2, J3, J4: Held clips in janitor and release
# ==========================================================================================================
@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    hold_shift_s=st.integers(min_value=-86_400, max_value=86_400),
    created_shift_h=st.integers(min_value=-200, max_value=0),
    delta=_BOUNDARY_DELTAS,
    ts_fmt=st.sampled_from(["utc_iso", "z_suffix", "plus_0530", "minus_0800", "naive_utc"]),
    camp_status=st.sampled_from(["open", "picked", "joined", "done"]),
    with_sidecar=st.booleans(),
)
def test_J1_held_clip_boundary(
    hold_shift_s: int,
    created_shift_h: int,
    delta: timedelta,
    ts_fmt: str,
    camp_status: str,
    with_sidecar: bool,
) -> None:
    hold_ts = BASE_TIME + timedelta(seconds=hold_shift_s)
    created_at = hold_ts + timedelta(hours=created_shift_h)
    now = hold_ts + delta
    expected_exists = (now - hold_ts) < timedelta(hours=janitor.HOLD_KEEP_H)

    with _make_hold_world() as w:
        cid = w.add_campaign("cr-j1", status=camp_status)
        clip_id, mp4, sidecar = w.add_clip(
            cid,
            status="excluded",
            created_at=created_at,
            with_sidecar=with_sidecar,
        )
        db.kv_set(
            w.conn,
            f"clip_hold:{clip_id}",
            json.dumps({"reason": "review", "ts": _format_hold_ts(hold_ts, ts_fmt), "by": "cli"}),
        )

        janitor.sweep(w.conn, w.cfg, now=now)
        assert mp4.exists() == expected_exists
        if with_sidecar:
            assert sidecar.exists() == expected_exists


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    d1=_BOUNDARY_DELTAS,
    d2=_BOUNDARY_DELTAS,
    d3=_BOUNDARY_DELTAS,
    kv_kind=st.sampled_from(["valid", "missing_ts", "corrupt_json", "empty_str"]),
    created_shift_h=st.integers(min_value=-120, max_value=0),
)
def test_J2_monotone_in_time(
    d1: timedelta,
    d2: timedelta,
    d3: timedelta,
    kv_kind: str,
    created_shift_h: int,
) -> None:
    t_early, t_mid, t_late = sorted([BASE_TIME + d1, BASE_TIME + d2, BASE_TIME + d3])
    created_at = BASE_TIME + timedelta(hours=created_shift_h)

    def _raw_kv() -> str:
        if kv_kind == "valid":
            return json.dumps({"reason": "hold", "ts": BASE_TIME.isoformat(), "by": "cli"})
        if kv_kind == "missing_ts":
            return json.dumps({"reason": "hold", "by": "cli"})
        if kv_kind == "corrupt_json":
            return "{not-valid-json"
        return ""

    # Independent single passes at ordered instants t_early <= t_mid:
    # if a pass at t_early deletes it, a pass at t_mid >= t_early also deletes it;
    # equivalently, if t_mid kept it, t_early <= t_mid also kept it.
    with _make_hold_world() as w_early:
        cid_e = w_early.add_campaign("cr-j2")
        clip_e, mp4_e, _ = w_early.add_clip(cid_e, clip_id="clipj20001", status="excluded", created_at=created_at)
        db.kv_set(w_early.conn, f"clip_hold:{clip_e}", _raw_kv())
        janitor.sweep(w_early.conn, w_early.cfg, now=t_early)
        exists_early = mp4_e.exists()

    with _make_hold_world() as w_mid:
        cid_m = w_mid.add_campaign("cr-j2")
        clip_m, mp4_m, _ = w_mid.add_clip(cid_m, clip_id="clipj20001", status="excluded", created_at=created_at)
        db.kv_set(w_mid.conn, f"clip_hold:{clip_m}", _raw_kv())
        janitor.sweep(w_mid.conn, w_mid.cfg, now=t_mid)
        exists_mid = mp4_m.exists()

    if not exists_early:
        assert not exists_mid
    if exists_mid:
        assert exists_early

    # Sequential passes at t_early <= t_mid <= t_late in one world:
    # once a pass deletes the file, no later pass finds it.
    with _make_hold_world() as w_seq:
        cid_s = w_seq.add_campaign("cr-j2")
        clip_s, mp4_s, _ = w_seq.add_clip(cid_s, clip_id="clipj20001", status="excluded", created_at=created_at)
        db.kv_set(w_seq.conn, f"clip_hold:{clip_s}", _raw_kv())

        janitor.sweep(w_seq.conn, w_seq.cfg, now=t_early)
        s1 = mp4_s.exists()
        assert s1 == exists_early

        janitor.sweep(w_seq.conn, w_seq.cfg, now=t_mid)
        s2 = mp4_s.exists()
        if not s1:
            assert not s2

        janitor.sweep(w_seq.conn, w_seq.cfg, now=t_late)
        s3 = mp4_s.exists()
        if not s2:
            assert not s3


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    delta_s=st.integers(min_value=-72 * 3600, max_value=300 * 3600),
    created_shift_h=st.integers(min_value=-200, max_value=24),
    live_status=st.sampled_from(["open", "picked", "joined"]),
    with_sidecar=st.booleans(),
)
def test_J3_unheld_excluded_failed_and_ready(
    delta_s: int,
    created_shift_h: int,
    live_status: str,
    with_sidecar: bool,
) -> None:
    now = BASE_TIME + timedelta(seconds=delta_s)
    created_at = BASE_TIME + timedelta(hours=created_shift_h)
    far_end = iso(max(now, BASE_TIME) + timedelta(days=30))

    with _make_hold_world() as w:
        cid = w.add_campaign("cr-j3", status=live_status, ends_at=far_end)
        _, mp4_excl, side_excl = w.add_clip(
            cid, clip_id="excl00001", status="excluded", created_at=created_at, with_sidecar=with_sidecar
        )
        _, mp4_fail, side_fail = w.add_clip(
            cid, clip_id="fail00001", status="failed", created_at=created_at, with_sidecar=with_sidecar
        )
        _, mp4_ready, side_ready = w.add_clip(
            cid, clip_id="rdy000001", status="ready", created_at=created_at, with_sidecar=with_sidecar
        )

        janitor.sweep(w.conn, w.cfg, now=now)

        assert not mp4_excl.exists()
        assert not mp4_fail.exists()
        assert mp4_ready.exists()
        if with_sidecar:
            assert not side_excl.exists()
            assert not side_fail.exists()
            assert side_ready.exists()


@settings(max_examples=150, deadline=None, derandomize=True)
@given(
    pre_release_s=st.integers(min_value=0, max_value=janitor.HOLD_KEEP_H * 3600 - 1),
    post_release_delta=_BOUNDARY_DELTAS,
    sweep_while_held=st.booleans(),
    live_status=st.sampled_from(["open", "picked", "joined"]),
    reason=st.sampled_from(["owner review", "audio check", ""]),
)
def test_J4_release_then_janitor(
    pre_release_s: int,
    post_release_delta: timedelta,
    sweep_while_held: bool,
    live_status: str,
    reason: str,
) -> None:
    after_now = BASE_TIME + timedelta(seconds=pre_release_s) + max(timedelta(0), post_release_delta)
    far_end = iso(max(after_now, BASE_TIME) + timedelta(days=30))

    with _make_hold_world() as w:
        cid = w.add_campaign("cr-j4", status=live_status, ends_at=far_end)
        clip_id, mp4, sidecar = w.add_clip(cid, clip_id="rel000001", status="ready", created_at=BASE_TIME)

        hold_args = ["clip-hold", clip_id, "--reason", reason] if reason else ["clip-hold", clip_id]
        assert w.run_cli(*hold_args) == 0
        # Anchor hold ts to BASE_TIME so pre_release_s is strictly inside the 72h hold window.
        db.kv_set(
            w.conn,
            f"clip_hold:{clip_id}",
            json.dumps({"reason": reason, "ts": BASE_TIME.isoformat(), "by": "cli"}),
        )

        if sweep_while_held:
            janitor.sweep(w.conn, w.cfg, now=BASE_TIME + timedelta(seconds=pre_release_s))
            assert mp4.exists()

        assert w.run_cli("clip-release", clip_id) == 0

        janitor.sweep(w.conn, w.cfg, now=after_now)
        assert mp4.exists()
        assert sidecar.exists()
