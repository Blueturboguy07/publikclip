"""PD2 tests: measured picture QC on real ffmpeg videos, review1 clips, and clip.run holding.

Derived strictly from PD2 in autoclip/docs/INVARIANTS.md and public signatures.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import clip, db, picture_qc
from autoclip.types import Source
from conftest import make_campaign

SEED = 20261227
FPS = 8
W, H = 1080, 1920


def _prop(n: int = 8):
    return settings(
        max_examples=n,
        deadline=None,
        database=None,
        suppress_health_check=list(HealthCheck),
    )


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        pytest.skip("ffmpeg not available")
    return exe


def _run_ffmpeg(args: list[str]) -> None:
    res = subprocess.run(
        [_ffmpeg(), "-v", "error", "-y", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"ffmpeg failed: {res.stderr}"


def _organic_scene_expr(w: int, h: int, duration: float) -> str:
    """Rich organic full-bleed moving scene (zero static bars or baked borders)."""
    sw, sh = max(64, w // 4), max(64, h // 4)
    return (
        f"color=c=gray:s={sw}x{sh}:r={FPS}:d={duration},"
        "geq="
        "r='128 + 65*sin(X/6 + T*2.1)*cos(Y/7 - T) + 35*sin((X+Y)/3 + T*3)':"
        "g='128 + 60*cos(X/5 - T*1.7)*sin(Y/6 + T) + 35*cos((X-Y)/4 - T*2)':"
        "b='128 + 62*sin(X/8 + Y/5 + T*1.3) + 35*sin((2*X-Y)/4)',"
        f"scale={w}:{h}:flags=neighbor,setsar=1,noise=alls=14:allf=t+u"
    )


def _make_clean_full(out: Path, duration: float = 2.0, w: int = W, h: int = H) -> Path:
    vf = _organic_scene_expr(w, h, duration) + ",format=yuv420p"
    _run_ffmpeg(["-f", "lavfi", "-i", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out)])
    return out


def _make_blur_bands_top_bottom(
    out: Path, duration: float = 2.0, band_h: int = 420
) -> Path:
    """1080x1920 video with blurred scaled background top & bottom and sharp center."""
    mid_h = H - 2 * band_h
    fc = (
        f"{_organic_scene_expr(W, mid_h, duration)}[src];"
        "[src]split=2[fg][bg0];"
        f"[bg0]scale={W}:{H},setsar=1,boxblur=28:5[bg];"
        f"[bg][fg]overlay=0:{band_h},setsar=1,format=yuv420p[v]"
    )
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


def _make_one_side_band(out: Path, side: str, band_px: int = 340, duration: float = 2.0) -> Path:
    """1080x1920 full-frame scene with a blurred or solid band on ONE side only."""
    if side == "top":
        fg_h = H - band_px
        fc = (
            f"{_organic_scene_expr(W, fg_h, duration)}[fg];"
            f"{_organic_scene_expr(W, H, duration)},boxblur=28:5[bg];"
            f"[bg][fg]overlay=0:{band_px},format=yuv420p[v]"
        )
    elif side == "bottom":
        fg_h = H - band_px
        fc = (
            f"{_organic_scene_expr(W, fg_h, duration)}[fg];"
            f"{_organic_scene_expr(W, H, duration)},boxblur=28:5[bg];"
            "[bg][fg]overlay=0:0,format=yuv420p[v]"
        )
    elif side == "left":
        fg_w = W - band_px
        fc = (
            f"{_organic_scene_expr(fg_w, H, duration)}[fg];"
            f"color=c=black:s={W}x{H}:r={FPS}:d={duration}[bg];"
            f"[bg][fg]overlay={band_px}:0,format=yuv420p[v]"
        )
    elif side == "right":
        fg_w = W - band_px
        fc = (
            f"{_organic_scene_expr(fg_w, H, duration)}[fg];"
            f"color=c=black:s={W}x{H}:r={FPS}:d={duration}[bg];"
            "[bg][fg]overlay=0:0,format=yuv420p[v]"
        )
    else:
        raise ValueError(side)
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


def _make_thin_border(out: Path, border_px: int = 28, color: str = "black", duration: float = 2.0) -> Path:
    inner_w = W - 2 * border_px
    inner_h = H - 2 * border_px
    vf = (
        f"{_organic_scene_expr(inner_w, inner_h, duration)},"
        f"pad={W}:{H}:{border_px}:{border_px}:{color},"
        "format=yuv420p"
    )
    _run_ffmpeg(["-f", "lavfi", "-i", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out)])
    return out


def _make_brief_border_segment(out: Path, total_s: float = 3.5, bad_start: float = 1.6, bad_dur: float = 0.5) -> Path:
    tail_s = round(total_s - bad_start - bad_dur, 3)
    fc = (
        f"{_organic_scene_expr(W, H, bad_start)}[a];"
        f"{_organic_scene_expr(W, 1080, bad_dur)},pad={W}:{H}:0:420:black[b];"
        f"{_organic_scene_expr(W, H, tail_s)}[c];"
        "[a][b][c]concat=n=3:v=1:a=0,format=yuv420p[v]"
    )
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


def _make_letterbox_inside_full(out: Path, bar_h: int = 360, duration: float = 2.0) -> Path:
    inner_h = H - 2 * bar_h
    vf = (
        f"{_organic_scene_expr(W, inner_h, duration)},"
        f"pad={W}:{H}:0:{bar_h}:black,"
        "format=yuv420p"
    )
    _run_ffmpeg(["-f", "lavfi", "-i", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out)])
    return out


def _make_dark_scene(out: Path, duration: float = 2.0) -> Path:
    """Dim but textured full-bleed footage (low luma, visible organic detail to all edges)."""
    vf = (
        f"color=c=black:s={W}x{H}:r={FPS}:d={duration},"
        "geq="
        "r='36 + 18*sin(X/23 + T)*cos(Y/29) + 10*sin((X+Y)/11)':"
        "g='34 + 16*cos(X/19 - T)*sin(Y/23) + 10*cos((X-Y)/13)':"
        "b='40 + 18*sin(X/31 + Y/17 + T) + 10*sin((2*X-Y)/15)',"
        "noise=alls=8:allf=t+u,"
        "format=yuv420p"
    )
    _run_ffmpeg(["-f", "lavfi", "-i", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", str(out)])
    return out


def _make_soft_focus_background(out: Path, duration: float = 2.0) -> Path:
    """Natural portrait bokeh: gently soft textured full background + sharp subject in center, no hard band edge."""
    fc = (
        f"{_organic_scene_expr(W, H, duration)}[raw];"
        "[raw]split=2[fg0][bg0];"
        "[bg0]gblur=sigma=3.5,noise=alls=6:allf=t[bg];"
        "[fg0]crop=520:760:280:520[fg];"
        "[bg][fg]overlay=280:520,format=yuv420p[v]"
    )
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


def _make_night_sky_lit_ground(out: Path, duration: float = 2.0) -> Path:
    """Dark textured night sky above a brighter textured ground with a curved natural horizon."""
    vf = (
        f"color=c=black:s={W}x{H}:r={FPS}:d={duration},"
        "geq="
        "r='if(lt(Y, 720 + 60*sin(X/140) + 18*sin(T*2)), "
        "28 + 14*sin(X/37)*cos(Y/41) + 20*gt(mod(X*17+Y*31,251),244), "
        "95 + 35*sin(X/29 + T) + 25*cos(Y/23))':"
        "g='if(lt(Y, 720 + 60*sin(X/140) + 18*sin(T*2)), "
        "32 + 12*cos(X/43)*sin(Y/37) + 20*gt(mod(X*17+Y*31,251),244), "
        "120 + 30*cos(X/31) + 25*sin(Y/19 + T))':"
        "b='if(lt(Y, 720 + 60*sin(X/140) + 18*sin(T*2)), "
        "58 + 18*sin((X+Y)/53) + 25*gt(mod(X*17+Y*31,251),244), "
        "85 + 25*sin(X/23) + 20*cos(Y/29))',"
        "noise=alls=8:allf=t+u,"
        "format=yuv420p"
    )
    _run_ffmpeg(["-f", "lavfi", "-i", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out)])
    return out


def _is_ok(res: dict) -> bool:
    """Read boolean pass flag (PD2 names 'ok'; tolerate 'passed' in behavioral tests while contract test enforces 'ok')."""
    if "ok" in res:
        return bool(res["ok"])
    return bool(res["passed"])


# ---------------------------------------------------------------------------
# PD2 schema contract test (strictly checks keys named in INVARIANTS.md PD2)
# ---------------------------------------------------------------------------

@pytest.mark.allow_ffmpeg
def test_pd2_measure_contract_clean_and_bad_clips(tmp_path: Path):
    """PD2 real contract: passed, frames_checked, and on failure plain reason + violations (time_s, edge, kind)."""
    clean_mp4 = _make_clean_full(tmp_path / "contract_clean.mp4", duration=1.0)
    res_clean = picture_qc.measure(clean_mp4)
    assert isinstance(res_clean, dict)
    assert res_clean.get("passed") is True, f"clean clip must set passed=True: {res_clean!r}"
    assert isinstance(res_clean.get("frames_checked"), int) and res_clean["frames_checked"] > 0, (
        f"clean clip must report positive frames_checked: {res_clean!r}"
    )
    assert not res_clean.get("violations"), f"clean clip must have no violations: {res_clean!r}"
    assert not res_clean.get("reason"), f"clean clip must have empty/no failure reason: {res_clean!r}"

    for label, bad_mp4, expected_kind in [
        ("thin_border", _make_thin_border(tmp_path / "contract_border.mp4", duration=1.0), "border"),
        ("blur_bands", _make_blur_bands_top_bottom(tmp_path / "contract_blur.mp4", duration=1.0), "blur"),
    ]:
        res_bad = picture_qc.measure(bad_mp4)
        assert isinstance(res_bad, dict)
        assert res_bad.get("passed") is False, f"{label} must set passed=False: {res_bad!r}"
        assert isinstance(res_bad.get("frames_checked"), int) and res_bad["frames_checked"] > 0, (
            f"{label} must report positive frames_checked: {res_bad!r}"
        )
        assert isinstance(res_bad.get("reason"), str) and len(res_bad["reason"].strip()) >= 8, (
            f"{label} must report a plain failure reason: {res_bad!r}"
        )
        viols = res_bad.get("violations")
        assert isinstance(viols, list) and len(viols) >= 1, (
            f"{label} must report non-empty violations list: {res_bad!r}"
        )
        first = viols[0]
        assert first.get("edge") in {"top", "bottom", "left", "right"}, f"bad violation edge: {first!r}"
        assert expected_kind in str(first.get("kind", "")).lower(), f"unexpected kind for {label}: {first!r}"
        assert isinstance(first.get("time_s"), (int, float)) and first["time_s"] >= 0.0, (
            f"bad violation time_s: {first!r}"
        )
        assert res_bad.get("edge") == first["edge"]
        assert res_bad.get("kind") == first["kind"]
        assert res_bad.get("time_s") == first["time_s"]


# ---------------------------------------------------------------------------
# PD2 behavioral real-video tests
# ---------------------------------------------------------------------------

@pytest.mark.allow_ffmpeg
def test_pd2_clean_full_picture_passes(tmp_path: Path):
    mp4 = _make_clean_full(tmp_path / "clean.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is True, f"clean full picture rejected: {res}"


@pytest.mark.allow_ffmpeg
def test_pd2_blur_bands_top_and_bottom_rejected(tmp_path: Path):
    mp4 = _make_blur_bands_top_bottom(tmp_path / "bands.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"blur bands top/bottom passed: {res}"
    assert str(res.get("reason", "")).strip(), f"failed clip missing plain reason: {res}"


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("side", ["top", "bottom", "left", "right"])
def test_pd2_one_side_only_band_rejected(tmp_path: Path, side: str):
    mp4 = _make_one_side_band(tmp_path / f"side_{side}.mp4", side=side)
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"one-side {side} band passed: {res}"
    assert str(res.get("reason", "")).strip(), f"missing plain reason: {res}"


@pytest.mark.allow_ffmpeg
def test_pd2_thin_border_rejected(tmp_path: Path):
    mp4 = _make_thin_border(tmp_path / "thin_border.mp4", border_px=28)
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"thin border passed: {res}"
    assert str(res.get("reason", "")).strip()


@pytest.mark.allow_ffmpeg
def test_pd2_brief_border_part_of_a_second_rejected(tmp_path: Path):
    mp4 = _make_brief_border_segment(tmp_path / "brief_band.mp4", total_s=3.5, bad_start=1.6, bad_dur=0.5)
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"brief mid-clip border passed (whole-clip sampling missed it): {res}"
    assert str(res.get("reason", "")).strip()


@pytest.mark.allow_ffmpeg
def test_pd2_letterbox_inside_full_picture_rejected(tmp_path: Path):
    mp4 = _make_letterbox_inside_full(tmp_path / "letterbox.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"letterbox bars passed: {res}"
    assert str(res.get("reason", "")).strip()


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("dims", [(1920, 1080), (1080, 1080), (720, 960)])
def test_pd2_wrong_size_rejected(tmp_path: Path, dims: tuple[int, int]):
    w, h = dims
    mp4 = _make_clean_full(tmp_path / f"wrong_{w}x{h}.mp4", w=w, h=h)
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"wrong aspect/size {w}x{h} passed: {res}"
    assert str(res.get("reason", "")).strip()


@pytest.mark.allow_ffmpeg
def test_pd2_dark_scene_passes(tmp_path: Path):
    mp4 = _make_dark_scene(tmp_path / "dark_scene.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is True, f"legitimate dark textured scene falsely rejected: {res}"


@pytest.mark.allow_ffmpeg
def test_pd2_soft_focus_background_passes(tmp_path: Path):
    mp4 = _make_soft_focus_background(tmp_path / "soft_focus.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is True, f"soft-focus background falsely rejected: {res}"


@pytest.mark.allow_ffmpeg
def test_pd2_night_sky_with_lit_ground_passes(tmp_path: Path):
    mp4 = _make_night_sky_lit_ground(tmp_path / "night_sky.mp4")
    res = picture_qc.measure(mp4)
    assert _is_ok(res) is True, f"night sky with lit ground falsely rejected: {res}"


@pytest.mark.allow_ffmpeg
def test_pd2_damaged_and_unreadable_files_return_false(tmp_path: Path):
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\xff\xab\x13" * 200)
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    missing = tmp_path / "does_not_exist.mp4"

    for p in (corrupt, empty, missing):
        res = picture_qc.measure(p)
        assert _is_ok(res) is False, f"damaged/missing file certified as ok: {p} -> {res}"
        assert str(res.get("reason", "")).strip()


# ---------------------------------------------------------------------------
# PD2 real review1 clips (skip only when absent)
# ---------------------------------------------------------------------------

def _review1_dir() -> Path | None:
    for candidate in (
        Path("/Users/alex/ps-check/ship/review1"),
        Path.home() / "ps-check/ship/review1",
    ):
        if candidate.is_dir():
            return candidate
    return None


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("clip_id", ["4c7e1fd5bd09", "cdd022e4b21c"])
def test_pd2_real_review1_clips_held(clip_id: str):
    root = _review1_dir()
    if root is None:
        pytest.skip("review1 clips folder absent")
    mp4 = root / clip_id / f"{clip_id}.mp4"
    if not mp4.is_file():
        pytest.skip(f"review1 clip absent: {mp4}")

    res = picture_qc.measure(mp4)
    assert _is_ok(res) is False, f"broken review1 clip {clip_id} passed picture_qc: {res}"
    assert str(res.get("reason", "")).strip()


# ---------------------------------------------------------------------------
# PD2 clip.run integration: measures the exact copied MP4 and holds bad clips
# ---------------------------------------------------------------------------

def _install_fake_pipeline(monkeypatch, env, rendered_mp4s: list[Path]):
    job_dir = env.cfg.home / "jobs" / "pd2-job-001"
    job_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    score_clips = []
    for i, src_mp4 in enumerate(rendered_mp4s, start=0):
        out_mp4 = job_dir / f"clip_{i + 1}.mp4"
        shutil.copy2(src_mp4, out_mp4)
        outputs.append({
            "clip": i,
            "clip_index": i,
            "job_id": "pd2-job-001",
            "path": str(out_mp4),
            "segments": [{"start": 10.0 * i, "end": 10.0 * i + 25.0}],
            "duration": 25.0,
            "score": 8.6 - 0.1 * i,
            "mode": "spoken",
            "captions_burned": True,
            "caption_preset": "viral_gold",
            "card_style": "headline",
            "hook_archetype": "bold_claim",
            "hook_overlay": {"text": f"Wait until you hear line {i + 1}", "archetype": "bold_claim"},
            "originality": ["captions", "headline"],
            "cap_dialogue_count": 6,
            "qc": {"ok": True},
        })
        score_clips.append({
            "clip": i,
            "score": 8.6 - 0.1 * i,
            "best_platform": "instagram",
            "summary": f"Wait until you hear line {i + 1}.",
            "quote": f"Wait until you hear line {i + 1}.",
            "mode": "spoken",
            "hashtags": ["#podcast", "#clips", "#comedy"],
        })
    (job_dir / "render.json").write_text(
        json.dumps({"job_id": "pd2-job-001", "captions_burned": True, "outputs": outputs}),
        encoding="utf-8",
    )
    (job_dir / "score.json").write_text(
        json.dumps({"job_id": "pd2-job-001", "clips": score_clips}),
        encoding="utf-8",
    )
    monkeypatch.setattr(clip, "_run_pipeline", lambda _cfg, _src, _opt: (job_dir, {"job_id": "pd2-job-001"}))
    monkeypatch.setattr(clip, "_compute_phash", lambda p: f"{abs(hash(Path(p).name)):016x}"[:16], raising=False)
    monkeypatch.setattr(clip, "_probe_duration", lambda _p: 25.0, raising=False)


@pytest.mark.allow_ffmpeg
def test_pd2_clip_run_measures_copied_mp4_and_holds_bad_clip(make_env, tmp_path: Path, monkeypatch):
    env = make_env()
    clean_mp4 = _make_clean_full(tmp_path / "clean_src.mp4", duration=1.5)
    bands_mp4 = _make_blur_bands_top_bottom(tmp_path / "bands_src.mp4", duration=1.5)
    src_video = _make_clean_full(tmp_path / "source.mp4", duration=1.5)

    campaign = make_campaign(
        id="pd2-full-camp",
        title="Full Screen Show",
        brief_text="Vertical 9:16 only, full screen, no borders and no blur fill.",
        required_mentions=["@showhost"],
    )
    db.save_campaign(env.conn, campaign, status="active")
    source = Source(campaign_id=campaign.id, path=str(src_video), sha256="a" * 64)
    db.save_source(env.conn, source)

    _install_fake_pipeline(monkeypatch, env, [clean_mp4, bands_mp4])

    measured_paths: list[Path] = []
    real_measure = picture_qc.measure

    def _spy_measure(p):
        measured_paths.append(Path(p))
        return real_measure(p)

    monkeypatch.setattr(picture_qc, "measure", _spy_measure)

    ready = clip.run(env.conn, env.cfg, source, campaign)

    assert len(measured_paths) == 2
    for mp in measured_paths:
        assert mp.is_file()
        assert env.cfg.clips_dir.resolve() in mp.resolve().parents

    assert len(ready) == 1
    rows = env.conn.execute(
        "SELECT id, status, json FROM clips WHERE campaign_id = ? ORDER BY id",
        (campaign.id,),
    ).fetchall()
    assert len(rows) == 2
    by_status = {r["status"]: r for r in rows}
    assert "ready" in by_status
    assert "excluded" in by_status
    ready_data = json.loads(by_status["ready"]["json"])
    excl_data = json.loads(by_status["excluded"]["json"])
    assert Path(ready_data["path"]) == Path(ready[0].path)
    excl_reason = (
        excl_data.get("exclude_reason")
        or db.kv_get(env.conn, f"exclude_reason:{by_status['excluded']['id']}")
        or ""
    )
    assert str(excl_reason).strip(), f"excluded clip must store a plain reason: {excl_data!r}"


@pytest.mark.allow_ffmpeg
def test_pd2_clip_run_does_not_hold_bands_when_campaign_is_not_full_screen(make_env, tmp_path: Path, monkeypatch):
    env = make_env()
    bands_mp4 = _make_blur_bands_top_bottom(tmp_path / "bands_ok.mp4", duration=1.5)
    src_video = _make_clean_full(tmp_path / "source_auto.mp4", duration=1.5)

    campaign = make_campaign(
        id="pd2-auto-camp",
        title="Auto Layout Show",
        brief_text="Vertical 9:16 only. Clip the funniest moments.",
    )
    db.save_campaign(env.conn, campaign, status="active")
    source = Source(campaign_id=campaign.id, path=str(src_video), sha256="b" * 64)
    db.save_source(env.conn, source)

    _install_fake_pipeline(monkeypatch, env, [bands_mp4])

    ready = clip.run(env.conn, env.cfg, source, campaign)
    assert len(ready) == 1


# ---------------------------------------------------------------------------
# Property / model test (fixed seed): independent PD2 geometry model
# ---------------------------------------------------------------------------

@pytest.mark.allow_ffmpeg
@seed(SEED)
@_prop(8)
@given(
    kind=st.sampled_from(["clean", "blur_tb", "letterbox", "thin_border", "wrong_size"]),
    band_px=st.integers(min_value=80, max_value=420),
)
def test_pd2_property_matches_independent_model(tmp_path_factory, kind: str, band_px: int):
    d = tmp_path_factory.mktemp("pd2_prop")
    out = d / f"{kind}_{band_px}.mp4"
    if kind == "clean":
        _make_clean_full(out, duration=1.0)
        expected_ok = True
    elif kind == "blur_tb":
        _make_blur_bands_top_bottom(out, duration=1.0, band_h=band_px)
        expected_ok = False
    elif kind == "letterbox":
        _make_letterbox_inside_full(out, duration=1.0, bar_h=band_px)
        expected_ok = False
    elif kind == "thin_border":
        _make_thin_border(out, duration=1.0, border_px=max(24, min(band_px, 80)))
        expected_ok = False
    else:
        _make_clean_full(out, duration=1.0, w=1280, h=720)
        expected_ok = False

    res = picture_qc.measure(out)
    assert _is_ok(res) is expected_ok, f"kind={kind} band_px={band_px} got {res}"
    if not expected_ok:
        assert str(res.get("reason", "")).strip()


# ---------------------------------------------------------------------------
# PD2 spread-out evidence tests: sparse hits, wandering depth, on-disk swap
# ---------------------------------------------------------------------------

def _make_spread_out_thin_hits(out: Path) -> Path:
    """6.0s clip with two far-apart thin edge hits separated by long clean segments."""
    fc = (
        f"{_organic_scene_expr(W, H, 1.2)}[c0];"
        f"{_organic_scene_expr(W - 56, H - 56, 0.6)},pad={W}:{H}:28:28:black,setsar=1[h1];"
        f"{_organic_scene_expr(W, H, 2.0)}[c1];"
        f"{_organic_scene_expr(W - 56, H - 56, 0.6)},pad={W}:{H}:28:28:black,setsar=1[h2];"
        f"{_organic_scene_expr(W, H, 1.6)}[c2];"
        "[c0][h1][c1][h2][c2]concat=n=5:v=1:a=0,setsar=1,format=yuv420p[v]"
    )
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


def _make_wandering_depth_borders(out: Path) -> Path:
    """4.0s clip whose top/bottom border depth changes across time (48 -> 144 -> 28 -> 210 px)."""
    segs = []
    labels = []
    for idx, bar_h in enumerate((48, 144, 28, 210)):
        inner_h = H - 2 * bar_h
        segs.append(
            f"{_organic_scene_expr(W, inner_h, 1.0)},pad={W}:{H}:0:{bar_h}:black,setsar=1[w{idx}]"
        )
        labels.append(f"[w{idx}]")
    fc = ";".join(segs) + ";" + "".join(labels) + f"concat=n={len(labels)}:v=1:a=0,setsar=1,format=yuv420p[v]"
    _run_ffmpeg([
        "-filter_complex", fc, "-map", "[v]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", str(out),
    ])
    return out


@pytest.mark.allow_ffmpeg
def test_pd2_spread_out_thin_edge_hits_with_clean_samples_between_rejected(tmp_path: Path):
    """PD2: far-apart thin edge hits separated by clean footage must still be caught over multiple samples."""
    mp4 = _make_spread_out_thin_hits(tmp_path / "spread_thin_hits.mp4")
    res = picture_qc.measure(mp4)
    assert res.get("passed") is False, f"spread-out thin edge hits slipped past QC: {res!r}"
    assert res.get("frames_checked", 0) >= 8, f"expected multi-sample inspection: {res!r}"
    viols = res.get("violations") or []
    assert viols, f"expected violation evidence for spread-out hits: {res!r}"
    assert viols[0]["time_s"] >= 0.8, f"first violation should occur after opening clean segment: {res!r}"
    assert (res.get("reason") or "").strip()


@pytest.mark.allow_ffmpeg
def test_pd2_wandering_depth_edge_hits_rejected(tmp_path: Path):
    """PD2: edge borders whose depth wanders across time must still be rejected."""
    mp4 = _make_wandering_depth_borders(tmp_path / "wandering_depth.mp4")
    res = picture_qc.measure(mp4)
    assert res.get("passed") is False, f"wandering-depth edge borders slipped past QC: {res!r}"
    assert res.get("frames_checked", 0) >= 8
    assert res.get("violations"), f"expected violation evidence: {res!r}"
    assert (res.get("reason") or "").strip()


@pytest.mark.allow_ffmpeg
def test_pd2_clip_replaced_on_disk_after_creation_rechecked_and_held_before_posting(
    make_env, tmp_path: Path, browser
):
    """PD2: if a previously clean ready clip is replaced on disk with a bad file before posting,
    posting must re-check the file on disk, hold/exclude it with a plain reason, and never open the browser.
    """
    from autoclip import post as post_mod
    from autoclip.types import ClipRecord

    env = make_env()
    campaign = make_campaign(
        id="pd2-disk-swap",
        title="Full Screen Podcast",
        brief_text="Full screen 9:16 required. No blur fill or borders.",
    )
    db.save_campaign(env.conn, campaign, status="active")

    clip_path = tmp_path / "swapped_clip.mp4"
    _make_clean_full(clip_path, duration=1.0)
    assert picture_qc.measure(clip_path).get("passed") is True

    rec = ClipRecord(
        id="clip-pd2-swap-1",
        campaign_id=campaign.id,
        source_sha256="b" * 64,
        job_id="job-swap-1",
        clip_index=0,
        path=str(clip_path),
        duration_s=1.0,
        score=88.0,
        best_platform="instagram",
        caption_text="#ad Wait until you hear this story\n\n#podcast #comedy #clips",
        hashtags=["#podcast", "#comedy", "#clips"],
        title="Wait until you hear this story",
    )
    db.save_clip(env.conn, rec)

    # Replace the clean file on disk with a bad blur-band clip AFTER creation
    bad_tmp = _make_blur_bands_top_bottom(tmp_path / "bad_replacement.mp4", duration=1.0)
    shutil.copy2(bad_tmp, clip_path)
    assert picture_qc.measure(clip_path).get("passed") is False

    key = f"{rec.id}:ig-1"
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) "
        "VALUES (?, ?, ?, ?, 'pending')",
        (rec.id, "ig-1", "instagram", key),
    )
    env.conn.commit()

    result = post_mod.post(
        env.cfg,
        "instagram",
        "ig-1",
        clip_path,
        rec.caption_text,
        rec.hashtags,
        None,
        key,
    )
    assert result.status != "published", f"PD2 breach: replaced bad clip was published: {result}"
    assert (result.error or "").strip(), f"expected plain hold reason for replaced bad clip, got: {result}"
    assert not browser.calls, f"PD2 breach: browser was touched for replaced bad clip: {browser.calls}"
