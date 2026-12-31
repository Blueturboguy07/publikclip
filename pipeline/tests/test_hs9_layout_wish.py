"""HS9 layout wish, rules E1 to E4 of docs/INVARIANTS.md (`layout_wish: "blurred_background"`).

Written from the rules and the public entry points: AutoclipStage, CameraStage, run_render, options_fingerprint, the
trajectory files and the clip records. Only the face models are replaced; faces are what the analysis says they are.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st

from headline_answers import answers_headlines
from publikclip_pipeline import config
from publikclip_pipeline.autoclip_profile import render as render_mod
from publikclip_pipeline.autoclip_profile.options import AutoclipOptions
from publikclip_pipeline.autoclip_profile.stage import AutoclipStage, options_fingerprint
from publikclip_pipeline.camera import asd as asd_mod
from publikclip_pipeline.camera import detect as detect_mod
from publikclip_pipeline.camera import stage as camera_mod
from publikclip_pipeline.captions import ass as ass_mod, burned_detect
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.models import registry
from publikclip_pipeline.render import ffmpeg_bin, qc as qc_mod, renderer
from publikclip_pipeline.scoring import llm as llm_mod

SEED = 20261230
WISH = "blurred_background"
OUT_W, OUT_H = 1080, 1920
ASD_FPS = 25
ONE_LINE = "Big news"
THREE_LINES = "Nobody in this whole studio expected the seventh box to change everything tonight"
WIDE = [(1920, 1080), (1280, 720), (2560, 1080), (1440, 1080), (1134, 1080)]   # 16:9, 16:9, 21:9, 4:3, 1.05:1
NOT_WIDE = [(1080, 1080), (1080, 1920), (720, 960)]


def _prop(n):
    return settings(max_examples=n, deadline=None, database=None, suppress_health_check=list(HealthCheck))


# --------------------------------------------------------------------------- the pipeline, with faces we choose

def _box(cx, cy, fh, sw, sh):
    """A face box in source pixels: centre and height as shares of the source, width 0.8 of the height."""
    h = fh * sh
    w = 0.8 * h
    return [int(cx * sw - w / 2), int(cy * sh - h / 2), int(cx * sw + w / 2), int(cy * sh + h / 2)]


def talkers(sw, sh, dur, *, drift=0.0, fh=0.22, cy=0.42):
    """Two people, left and right, who speak in turns of 2 s and move by `drift` of the width."""
    def build():
        n = int(dur * ASD_FPS)
        tracks, faces = [], {f: [] for f in range(n)}
        for k, base in enumerate((0.22, 0.78)):
            sign = 1 if k == 0 else -1
            boxes = [_box(base + sign * drift * np.sin(f / 9.0), cy, fh, sw, sh) for f in range(n)]
            for f, b in enumerate(boxes):
                faces[f].append(b)
            tracks.append(asd_mod.ScoredTrack(
                start=0,
                centres=[(b[0] + b[2]) / 2 / sw for b in boxes],
                centres_y=[(b[1] + b[3]) / 2 / sh for b in boxes],
                areas=[(b[2] - b[0]) * (b[3] - b[1]) / (sw * sh) for b in boxes],
                scores=[3.0 if (f // (2 * ASD_FPS)) % 2 == k else -3.0 for f in range(n)],
                x1s=[b[0] / sw for b in boxes],
                x2s=[b[2] / sw for b in boxes],
            ))
        return tracks, faces, n
    return build


def fixed_faces(sw, sh, dur, boxes):
    """One or more still faces given as source pixel boxes; the first one speaks."""
    def build():
        n = int(dur * ASD_FPS)
        tracks = [asd_mod.ScoredTrack(
            start=0, centres=[(b[0] + b[2]) / 2 / sw] * n, centres_y=[(b[1] + b[3]) / 2 / sh] * n,
            areas=[(b[2] - b[0]) * (b[3] - b[1]) / (sw * sh)] * n, scores=[3.0 if k == 0 else -3.0] * n,
            x1s=[b[0] / sw] * n, x2s=[b[2] / sw] * n) for k, b in enumerate(boxes)]
        return tracks, {f: [list(b) for b in boxes] for f in range(n)}, n
    return build


def _words(dur):
    out, at, i = [], 0.1, 0
    text = "we opened box seven and the whole studio went completely silent right there".split()
    while at + 0.3 < dur:
        out.append({"word": text[i % len(text)], "start": round(at, 3), "end": round(at + 0.25, 3)})
        at, i = at + 0.32, i + 1
    return out


def make_clip(root, sw, sh, faces, options, *, dur=4.0, hook=ONE_LINE, mode="speech", cuts=(), media="fake.mp4",
              finished=False, stub_looks=True, fake_render=True):
    """Camera stage, then render stage, for one planned clip. Returns (trajectory, clip record, render result)."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "scenes.json").write_text(json.dumps([float(c) for c in cuts]))
    curves = root / "curves.json"
    n10 = int(dur * 10) + 10
    loud = [0.6 if i % 12 < 3 else 0.1 for i in range(n10)]
    curves.write_text(json.dumps({"rms": loud, "dynamics": [v * 3 for v in loud], "grid_sec": 0.1,
                                  "arousal": loud, "arousal_grid_sec": 0.1}))
    words = _words(dur)
    opts = {"info_card": False, "graphics": False, "sfx": False, "keyword_callouts": False, "visual_overlays": False,
            "tighten": False, **options}
    cam = config.CameraSettings(punch_in=True, zoom_lock_per_scene=False, punch_in_sensitivity=2.0)
    stgs = config.Settings(profile="autoclip", autoclip=opts, camera=cam)
    unit = {"start": 0.0, "end": dur, "duration": dur, "segments": [{"start": 0.0, "end": dur}], "mode": mode,
            "caption_preset": "classic", "layer_types": ["hook"], "layers": [{"type": "text_info", "adds_info": True}],
            "prepublish_score": 80, "kind": "single", "payoff_end": dur - 0.5,
            "hook_overlay": {"text": hook, "archetype": "curiosity_gap", "start": 0.0, "end": dur, "emoji": []}}
    if mode != "speech":
        unit["text_from_frames"] = True
    if finished:
        unit["finished_edit"] = True
    segment = {"start": 0.0, "end": dur, "speaker": 0, "words": words}
    plan = {"order": [0], "units": {"0": unit}, "options_fingerprint": options_fingerprint(opts)}
    if finished:
        plan["finished_edit"] = True
    prior = {
        "ingest": {"media_path": str(media), "probe": {"width": sw, "height": sh, "duration": dur + 1,
                                                       "duration_sec": dur + 1, "fps": 25.0}},
        "asr": {"mode": mode, "segments": [segment], "word_count": len(words)},
        "diarize": {"segments": [segment],
                    "turns": [{"start": s, "end": min(dur, s + 2.0), "speaker": int(s // 2) % 2}
                              for s in np.arange(0.0, dur, 2.0).tolist()]},
        "events": {"timeline": [{"type": "laughter", "start": dur * 0.6, "end": dur * 0.7, "score": 0.9,
                                 "intensity": 0.9, "confidence": 0.9}], "curves_path": str(curves)},
        "score": {"clips": [{"start": 0.0, "end": dur}]},
        "autoclip": plan,
    }
    job = queue.create_job("file", str(media), json.dumps(stgs.to_json()))
    job_dir = job.dir
    (job_dir / "scenes.json").write_text(json.dumps([float(c) for c in cuts]))
    ctx = SimpleNamespace(job=job, job_dir=job_dir, settings=stgs, prior=prior, emit=lambda *a, **k: None)

    with pytest.MonkeyPatch.context() as mp:
        def analyse(_media, start, end, *a, **k):
            tracks, boxes, n = faces()
            return asd_mod.AsdAnalysis(tracks=tracks, frame_count=n, fps=ASD_FPS,
                                       scene_cuts=[int(round(c * ASD_FPS)) for c in cuts], faces=boxes)

        mp.setattr(registry, "ensure", lambda *a, **k: Path("fake.onnx"))
        mp.setattr(detect_mod, "FaceDetector", lambda *a, **k: object())
        mp.setattr(asd_mod, "AsdModel", lambda *a, **k: object())
        mp.setattr(asd_mod, "analyze_clip", analyse)
        if stub_looks:
            mp.setattr(camera_mod.marks_mod, "look", lambda *a, **k: [])
            mp.setattr(camera_mod.tiles, "look", lambda *a, **k: {})
            mp.setattr(camera_mod, "_sample_gray_frames", lambda *a, **k: {})
            mp.setattr(asd_mod, "exact_cut", lambda *a, **k: None)
        camera_out = camera_mod.CameraStage().run(ctx)
        traj = json.loads(Path(camera_out["trajectories"]["0"]).read_text())
        prior["camera"] = camera_out

        if fake_render:
            def fake_unit(_media, out_path, *a, **k):
                out_path.write_bytes(b"x")
                return {"ok": True, "lufs": -14.0}

            mp.setattr(render_mod, "render_unit", fake_unit)
            mp.setattr(ffmpeg_bin, "supports_captions", lambda: True)
            mp.setattr(ass_mod, "emoji_probe", lambda: False)
            mp.setattr(burned_detect, "detect_burned_captions",
                       lambda *a, **k: burned_detect.BurnedCaptionResult(has_burned_captions=False))
            mp.setattr(renderer, "verify_output", lambda p, d: {"ok": True, "duration": d, "width": 1080, "height": 1920})
            mp.setattr(render_mod.phash, "clip_phash", lambda *a, **k: None)
            mp.setattr(qc_mod, "verify_burned_subtitles", lambda *a, **k: SimpleNamespace(
                ok=True, reason="ok", to_json=lambda: {"ok": True}))
        result = render_mod.run_render(ctx)
    assert len(result["outputs"]) == 1, result
    return traj, result["outputs"][0], result


REFUSAL = "No clip passed the profile rules."


@dataclass(frozen=True)
class Refused:
    """The engine made no clip and said why: a legal outcome, which E3 and E4 compare like any other."""
    message: str


def outcome(root, sw, sh, faces, options, **kw):
    """make_clip, with a refusal of the engine as a result. Any other error still ends the test."""
    try:
        return make_clip(root, sw, sh, faces, options, **kw)
    except Exception as error:  # noqa: BLE001
        if not str(error).startswith(REFUSAL):
            raise
        return Refused(str(error))


def both(tmp, sw, sh, faces, options=None, **kw):
    """The same clip without and with the wish: each is what make_clip returns, or Refused."""
    options = options or {}
    plain = outcome(Path(tmp) / "plain", sw, sh, faces, options, **kw)
    wished = outcome(Path(tmp) / "wish", sw, sh, faces, {**options, "layout_wish": WISH}, **kw)
    return plain, wished


def assert_most_give_a_clip(gave):
    """A property that compares outcomes must not pass on refusals alone."""
    assert gave and sum(gave) >= 0.8 * len(gave), f"only {sum(gave)} of {len(gave)} generated inputs gave a clip"


# An absolute path into a job folder, as macOS ("/...") or Windows ("D:\\...") writes it, up to and with the job id.
_JOB_FOLDER = re.compile(r"^(?:[A-Za-z]:)?[\\/].*?[\\/]jobs[\\/][^\\/]+[\\/]")


def _comparable(record):
    """A record with the folder of this run's job taken out of every path in it. What is inside the job folder stays,
    with "/" between its parts; text that is not such a path stays as it is."""
    if isinstance(record, dict):
        return {k: _comparable(v) for k, v in record.items()}
    if isinstance(record, (list, tuple)):
        return [_comparable(v) for v in record]
    if isinstance(record, str) and (folder := _JOB_FOLDER.match(record)):
        return "JOB/" + record[folder.end():].replace("\\", "/")
    return record


def assert_same_clip(plain, wished, rule="E3 or E4"):
    """Both gave the same clip, or both were refused with the same message. True when there is a clip."""
    if isinstance(plain, Refused) or isinstance(wished, Refused):
        assert isinstance(plain, Refused) and isinstance(wished, Refused), (
            f"{rule}: refused only {'without' if isinstance(plain, Refused) else 'with'} the option: {plain!r:.300} "
            f"/ {wished!r:.300}")
        assert _comparable(plain.message) == _comparable(wished.message), f"{rule}: refused with another message"
        return False
    a, b = dict(plain[0]), dict(wished[0])
    assert a == b, f"{rule}: the trajectory (layout and plan of the camera) differs with the option"
    assert _comparable(plain[1]) == _comparable(wished[1]), f"{rule}: the clip record differs with the option"
    return True


@pytest.mark.parametrize("plain,wished", [(Refused(REFUSAL + " a"), Refused(REFUSAL + " b")),
                                          (Refused(REFUSAL), ({}, {}, {})), (({}, {}, {}), Refused(REFUSAL))],
                         ids=["other-message", "only-without", "only-with"])
def test_hs9_outcomes_that_differ_in_refusal_do_not_compare_as_equal(plain, wished):
    with pytest.raises(AssertionError, match="refused"):
        assert_same_clip(plain, wished)


_HOMES = {"windows": ("D:\\a\\publikclip\\.publikclip-home\\jobs", "\\"), "macos": ("/Users/x/.publikclip/jobs", "/")}


@pytest.mark.parametrize("system", _HOMES)
def test_hs9_records_compare_without_the_job_folder_and_nothing_else(system):
    home, sep = _HOMES[system]

    def record(job, name="clip_00", layout="full", score=80, note=r"a \ b/jobs/c"):
        folder = sep.join([home, job, "clips", name])
        return {"path": folder + ".mp4", "ass": folder + ".ass", "edit_source": {"video": folder + ".src.mp4"},
                "layout": layout, "score": score, "positions": {"boxes": [[1, 2, 3, 4]]}, "note": note}

    base = _comparable(record("20261231-055217-40f82f"))
    assert base == _comparable(record("20261231-055219-aaaaaa")), "only the job folder differs"
    assert base["path"] == "JOB/clips/clip_00.mp4" and base["edit_source"]["video"] == "JOB/clips/clip_00.src.mp4"
    other = "20261231-055219-aaaaaa"
    for changed in ({"name": "clip_01"}, {"layout": "bands"}, {"score": 81}, {"note": r"a / b/jobs/c"}):
        assert base != _comparable(record(other, **changed)), f"a difference is hidden: {changed}"


# --------------------------------------------------------------------------- independent models of the rules

def assert_whole_width(traj, sw, sh, source_cut_frames=()):
    """E1: every frame shows all of the width, centred, from start to end; no punch, no cut to a crop."""
    want_h = sw * OUT_H / OUT_W
    assert len(traj["frames"]) >= 2
    for n, (x, y, w, h) in enumerate(traj["frames"]):
        assert abs(x) <= 0.5 and abs(w - sw) <= 0.5, f"E1: frame {n} does not show the whole width: {[x, y, w, h]}"
        assert abs((y + h / 2) - sh / 2) <= 1.5, f"E1: frame {n} is not centred: {[x, y, w, h]}"
        assert abs(h - want_h) <= 2.0, f"E1: frame {n} is stretched or cropped: {[x, y, w, h]}"
    assert not traj["punches"], f"E1: a punch {traj['punches']}"
    extra = [c for c in traj["cuts"] if all(abs(c - s) > 1 for s in source_cut_frames)]
    assert not extra, f"E1: a cut that the source does not have: {extra}"


def boxes_by_kind(record):
    boxes = record["positions"]["boxes"]
    captions = [b["box"] for b in boxes if "caption" in b["what"]]
    head = [b["box"] for b in boxes if "caption" not in b["what"] and "credit" not in b["what"]]
    assert captions and head, f"positions lists no headline or no captions: {boxes}"
    return head, captions


def picture_rows(sw, sh):
    high = OUT_W * sh / sw
    return (OUT_H - high) / 2, (OUT_H + high) / 2


def assert_safe_area(boxes):
    for x1, y1, x2, y2 in boxes:
        assert x1 >= 0 and x2 <= OUT_W and y1 >= 249.6 - 1 and y2 <= 1536 + 1, (x1, y1, x2, y2)
        if y1 < 1536 and y2 > 864:
            assert x2 <= 950.4 + 1, f"under the buttons of the apps: {(x1, y1, x2, y2)}"


# --------------------------------------------------------------------------- E1

@seed(SEED)
@_prop(20)
@given(size=st.sampled_from(WIDE), dur=st.sampled_from([3.0, 4.0, 6.0]), drift=st.floats(0.0, 0.2),
       fh=st.floats(0.12, 0.42), cy=st.floats(0.35, 0.6), n_cuts=st.integers(0, 3),
       mode=st.sampled_from(["speech", "speech", "action"]))
def test_hs9_e1_property_every_frame_shows_the_whole_width(size, dur, drift, fh, cy, n_cuts, mode):
    sw, sh = size
    cuts = [round(dur * (k + 1) / (n_cuts + 1), 2) for k in range(n_cuts)]
    with tempfile.TemporaryDirectory() as tmp:
        traj, record, _ = make_clip(tmp, sw, sh, talkers(sw, sh, dur, drift=drift, fh=fh, cy=cy),
                                    {"layout_wish": WISH}, dur=dur, cuts=cuts, mode=mode)
    assert_whole_width(traj, sw, sh, [round(c * traj["fps"]) for c in cuts])
    assert record.get("whole_share") == 1.0, f"E1: whole_share={record.get('whole_share')}"
    assert record.get("layout") in ("full", "tall", "bands"), record.get("layout")


def test_hs9_e1_without_the_wish_the_same_source_is_cropped_and_cut(tmp_path):
    """The control of E1: these faces do make the engine crop and change the framing when nothing is wished."""
    sw, sh = 1920, 1080
    traj, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 6.0, drift=0.05), {}, dur=6.0, cuts=[3.0])
    assert any(w < sw - 1 for _, _, w, _ in traj["frames"])
    assert len({tuple(f) for f in traj["frames"]}) > 1
    assert record.get("whole_share") is None, record.get("whole_share")


@pytest.mark.parametrize("sw,sh", WIDE)
def test_hs9_e1_wide_sources_of_every_shape_record_whole_share_one(tmp_path, sw, sh):
    traj, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 4.0), {"layout_wish": WISH}, cuts=[2.0])
    assert_whole_width(traj, sw, sh, [round(2.0 * traj["fps"])])
    assert record.get("whole_share") == 1.0


def test_hs9_e1_clip_without_any_face_is_whole_width(tmp_path):
    traj, record, _ = make_clip(tmp_path, 1280, 720, fixed_faces(1280, 720, 4.0, []), {"layout_wish": WISH})
    assert_whole_width(traj, 1280, 720)
    assert record.get("whole_share") == 1.0


# --------------------------------------------------------------------------- E1 on rendered pixels

def _marked_source(out: Path, w=1280, h=720, dur=4.0, fps=25, cut_at=2.0, bar=48):
    """A moving, textured picture with a pure red bar at its far left and a pure green bar at its far right, and a
    camera cut in the middle."""
    n = int(dur * fps)
    wav = ["-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000:duration={dur}"]
    proc = subprocess.Popen(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
         "-r", str(fps), "-i", "-", *wav, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)], stdin=subprocess.PIPE)
    yy, xx = np.mgrid[0:h, 0:w]
    for i in range(n):
        block = 8 if i < cut_at * fps else 24
        grid = (((xx + 2 * i) // block + yy // block) % 2) * 140 + 60
        rgb = np.repeat(grid[:, :, None], 3, axis=2).astype(np.uint8)
        rgb[:, :bar] = (255, 0, 0)
        rgb[:, -bar:] = (0, 255, 0)
        proc.stdin.write(rgb.tobytes())
    proc.stdin.close()
    assert proc.wait(timeout=300) == 0
    return out


def _frames(video, fps=4):
    raw = subprocess.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(video), "-vf", f"fps={fps}", "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True, check=True, timeout=300).stdout
    size = OUT_W * OUT_H * 3
    return [np.frombuffer(raw[i:i + size], np.uint8).reshape(OUT_H, OUT_W, 3).astype(float)
            for i in range(0, len(raw) - size + 1, size)]


def _detail(band):
    return float(np.abs(np.diff(band.mean(axis=2), axis=1)).mean())


def _both_edges(f, sw, sh):
    """Whether a frame shows the red left and the green right edge of the marked source where the whole width puts them."""
    top, bottom = picture_rows(sw, sh)
    bar_out = 48 * OUT_W / sw
    rows = f[int(top) + 8:int(bottom) - 8]
    left = rows[:, 4:int(bar_out) - 6].mean(axis=(0, 1))
    right = rows[:, OUT_W - int(bar_out) + 6:OUT_W - 4].mean(axis=(0, 1))
    return bool(left[0] > 180 and left[1] < 90 and right[1] > 180 and right[0] < 90)


def test_hs9_e1_rendered_pixels_show_both_far_edges_over_the_blurred_copy(tmp_path):
    src = _marked_source(tmp_path / "src.mp4")
    sw, sh = 1280, 720
    _, plain, _ = make_clip(tmp_path / "plain", sw, sh, talkers(sw, sh, 4.0, drift=0.08, fh=0.3, cy=0.5), {}, dur=4.0,
                            cuts=[2.0], media=src, stub_looks=False, fake_render=False)
    assert any(not _both_edges(f, sw, sh) for f in _frames(plain["path"])), "control: both edges show without the wish"
    traj, record, _ = make_clip(tmp_path / "job", sw, sh, talkers(sw, sh, 4.0, drift=0.08, fh=0.3, cy=0.5),
                                {"layout_wish": WISH}, dur=4.0, cuts=[2.0], media=src, stub_looks=False,
                                fake_render=False)
    assert record.get("whole_share") == 1.0, record.get("whole_share")
    frames = _frames(record["path"])
    assert len(frames) >= 14
    top, bottom = picture_rows(sw, sh)
    bar_out = 48 * OUT_W / sw
    for n, f in enumerate(frames):
        rows = f[int(top) + 8:int(bottom) - 8]
        left = rows[:, 4:int(bar_out) - 6].mean(axis=(0, 1))
        right = rows[:, OUT_W - int(bar_out) + 6:OUT_W - 4].mean(axis=(0, 1))
        assert left[0] > 180 and left[1] < 90 and left[2] < 90, f"left edge of the source not visible at {n / 4}s: {left}"
        assert right[1] > 180 and right[0] < 90 and right[2] < 90, f"right edge not visible at {n / 4}s: {right}"
        above, below = f[20:int(top) - 260], f[1600:1900]
        picture = f[int(top) + 8:int(bottom) - 8, 100:980]
        assert _detail(above) < 0.5 * _detail(picture), f"above the picture is not blurred at {n / 4}s"
        assert _detail(below) < 0.5 * _detail(picture), f"below the picture is not blurred at {n / 4}s"


# --------------------------------------------------------------------------- E2

@pytest.mark.parametrize("hook,lines", [(ONE_LINE, 1), (THREE_LINES, 3)])
@pytest.mark.parametrize("sw,sh", [(1920, 1080), (2560, 1080), (1440, 1080)])
def test_hs9_e2_headline_above_and_captions_below_the_picture(tmp_path, sw, sh, hook, lines):
    traj, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 4.0), {"layout_wish": WISH}, hook=hook)
    head, captions = boxes_by_kind(record)
    assert_safe_area(head + captions)
    top, bottom = picture_rows(sw, sh)
    assert max(b[3] for b in head) <= top + 1, f"E2: headline over the picture (top {top}): {head}"
    for b in captions:
        if b[3] - b[1] <= 1497.6 - bottom:          # there is room for this caption between picture and strip end
            assert b[1] >= bottom - 1, f"E2: caption over the picture (bottom {bottom}): {b}"
        else:
            assert b[1] >= 1344 - 1, f"E2: caption not below, though the strip is there: {b}"
    if lines == 3:
        assert max(b[3] for b in head) - min(b[1] for b in head) > 150, f"the long headline is not several lines: {head}"
    assert record.get("whole_share") == 1.0


@seed(SEED)
@_prop(20)
@given(size=st.sampled_from([(1920, 1080), (1280, 720), (2560, 1080), (3840, 1080)]),
       words=st.integers(1, 14), fh=st.floats(0.12, 0.5), cy=st.floats(0.3, 0.7), drift=st.floats(0.0, 0.15))
def test_hs9_e2_property_text_in_the_blur_inside_the_safe_area(size, words, fh, cy, drift):
    sw, sh = size
    hook = " ".join(THREE_LINES.split()[:words])
    with tempfile.TemporaryDirectory() as tmp:
        _, record, _ = make_clip(tmp, sw, sh, talkers(sw, sh, 4.0, fh=fh, cy=cy, drift=drift),
                                 {"layout_wish": WISH}, hook=hook)
    head, captions = boxes_by_kind(record)
    assert_safe_area(head + captions)
    top, bottom = picture_rows(sw, sh)
    assert max(b[3] for b in head) <= top + 1, f"E2: headline over the picture: {head} top={top}"
    assert min(b[1] for b in captions) >= bottom - 1, f"E2: caption over the picture: {captions} bottom={bottom}"


@pytest.mark.parametrize("sw,sh", [(1100, 1080), (1400, 1080)], ids=["1.02-wide", "1.30-wide"])
def test_hs9_e2_where_there_is_room_the_text_makes_way_for_a_tall_picture(tmp_path, sw, sh):
    """Sources whose picture reaches the usual places of the texts. 1100x1080: the picture starts at y 430, the usual
    three line headline ends at 446. 1400x1080: the picture ends at 1376.6, the usual caption starts at 1364."""
    _, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 4.0), {"layout_wish": WISH}, hook=THREE_LINES)
    head, captions = boxes_by_kind(record)
    assert_safe_area(head + captions)
    top, bottom = picture_rows(sw, sh)
    assert max(b[3] for b in head) <= top, f"E2: headline over the picture (top {top}): {head}"
    if 1497.6 - bottom >= max(b[3] - b[1] for b in captions):
        assert min(b[1] for b in captions) >= bottom - 0.5, f"E2: caption over the picture (bottom {bottom}): {captions}"
    assert record.get("whole_share") == 1.0


@pytest.mark.parametrize("sw,sh", [(1920, 1080), (2560, 1080), (1440, 1080), (1296, 1080), (1134, 1080)],
                         ids=["16:9", "21:9", "4:3", "6:5", "1.05"])
def test_hs9_e2_hs15d_captions_stay_in_their_strip(tmp_path, sw, sh):
    """HS15 (d), which E2 does not withdraw: every caption lies between 0.70 and 0.78 of the height when a place there
    is clear of eyes, mouth and chin (here both faces end far above the strip)."""
    _, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 4.0, fh=0.15, cy=0.2), {"layout_wish": WISH})
    _, captions = boxes_by_kind(record)
    for b in captions:
        assert b[1] >= 1344 - 1 and b[3] <= 1497.6 + 1, f"HS15 (d): caption outside 1344 to 1497.6: {b}"


# --------------------------------------------------------------------------- E3

# A source 1.05 times as wide as high: its whole width covers y 446 to 1474 of the screen, so no caption fits below it
# (strip 1344 to 1497.6). A face whose mouth and chin fill the strip leaves captions no clear place (HS12).
NEAR = (1134, 1080)
MOUTH_OVER_THE_STRIP = [267, 600, 867, 1080]
SECOND_FACE = [267, 400, 867, 900]


def test_hs9_e3_control_the_same_shape_with_a_free_strip_takes_the_wish(tmp_path):
    sw, sh = NEAR
    traj, record, _ = make_clip(tmp_path, sw, sh, fixed_faces(sw, sh, 4.0, [[467, 150, 667, 400]]), {"layout_wish": WISH})
    assert_whole_width(traj, sw, sh)
    assert record.get("whole_share") == 1.0


@pytest.mark.parametrize("boxes", [[MOUTH_OVER_THE_STRIP], [MOUTH_OVER_THE_STRIP, SECOND_FACE]],
                         ids=["mouth-fills-the-strip", "two-faces"])
def test_hs9_e3_no_clear_place_for_captions_gives_the_clip_without_the_wish(tmp_path, boxes):
    sw, sh = NEAR
    plain, wished = both(tmp_path, sw, sh, fixed_faces(sw, sh, 4.0, boxes))
    assert_same_clip(plain, wished)


def test_hs9_e3_property_blocked_strip_equals_no_wish():
    gave = []

    @seed(SEED)
    @_prop(15)
    @given(left=st.integers(240, 300), top=st.integers(560, 640), width=st.integers(560, 620),
           hook=st.sampled_from([ONE_LINE, THREE_LINES]))
    def run(left, top, width, hook):
        sw, sh = NEAR
        face = [left, top, left + width, sh]
        with tempfile.TemporaryDirectory() as tmp:
            plain, wished = both(tmp, sw, sh, fixed_faces(sw, sh, 4.0, [face]), hook=hook)
        gave.append(assert_same_clip(plain, wished, "E3"))

    run()
    assert_most_give_a_clip(gave)


# --------------------------------------------------------------------------- E4: where the wish has no effect

def test_hs9_e4_property_sources_that_are_not_wide_are_unchanged():
    gave = []

    @seed(SEED)
    @_prop(15)
    @given(size=st.sampled_from(NOT_WIDE), fh=st.floats(0.12, 0.35), cy=st.floats(0.3, 0.6),
           drift=st.floats(0.0, 0.15))
    def run(size, fh, cy, drift):
        sw, sh = size
        with tempfile.TemporaryDirectory() as tmp:
            plain, wished = both(tmp, sw, sh, talkers(sw, sh, 4.0, fh=fh, cy=cy, drift=drift), cuts=[2.0])
        gave.append(assert_same_clip(plain, wished, "E4"))

    run()
    assert_most_give_a_clip(gave)


def test_hs9_e4_property_full_music_option_and_finished_are_unchanged():
    gave = []

    @seed(SEED)
    @_prop(15)
    @given(size=st.sampled_from(WIDE), fh=st.floats(0.12, 0.45), cy=st.floats(0.3, 0.65),
           drift=st.floats(0.0, 0.15), kind=st.sampled_from(["full", "music option", "finished"]))
    @example(size=(1920, 1080), fh=0.25, cy=0.5, drift=0.125, kind="full")  # refused without and with (Windows)
    def run(size, fh, cy, drift, kind):
        sw, sh = size
        options = {"full": {"picture_layout": "full"}, "music option": {"music_video": True}}.get(kind, {})
        kw = {"finished": {"finished": True}}.get(kind, {})
        with tempfile.TemporaryDirectory() as tmp:
            plain, wished = both(tmp, sw, sh, talkers(sw, sh, 4.0, fh=fh, cy=cy, drift=drift), options, **kw)
        gave.append(assert_same_clip(plain, wished, f"E4 ({kind})"))

    run()
    assert_most_give_a_clip(gave)


@pytest.mark.parametrize("sw,sh", [(1920, 1080), (1440, 1080)])
def test_hs9_e4_a_music_source_is_a_music_video_and_unchanged(tmp_path, sw, sh):
    """A source that the engine reads as music (no option says so) makes music video clips."""
    plain, wished = both(tmp_path, sw, sh, talkers(sw, sh, 4.0), mode="music")
    if assert_same_clip(plain, wished, "E4, music video"):
        assert wished[1].get("whole_share") is None, "HS9: whole_share is absent on a music video"


@pytest.mark.parametrize("sw,sh", WIDE)
def test_hs9_e4_no_option_records_no_whole_share_and_crops_as_before(tmp_path, sw, sh):
    traj, record, _ = make_clip(tmp_path, sw, sh, talkers(sw, sh, 4.0), {})
    assert record.get("whole_share") is None, record.get("whole_share")
    assert any(w < sw - 1 for _, _, w, _ in traj["frames"])


# --------------------------------------------------------------------------- E4 and the value of the option

def _fingerprint(extra):
    return options_fingerprint({"min_length_s": 3.0, **extra})


def assert_same_layout_and_plan(plain, wished):
    """E4 for an option that is given but not in force: the fingerprint may differ, layout and plan may not."""
    if assert_same_clip(plain, wished, "E4"):
        assert plain[1].get("layout") == wished[1].get("layout"), "E4: another layout with the option"


@seed(SEED)
@_prop(20)
@given(value=st.one_of(st.text(min_size=1, max_size=30), st.sampled_from(
    ["blurred", "Blurred_Background", "blurred_background ", "blurred-background", "tall", "bands", "none"]),
    st.booleans(), st.integers()))
def test_hs9_e4_property_unknown_value_gives_the_same_layout_and_plan(value):
    if value == WISH:
        return
    sw, sh = 1920, 1080
    faces = talkers(sw, sh, 4.0)
    with tempfile.TemporaryDirectory() as tmp:
        plain = make_clip(Path(tmp) / "plain", sw, sh, faces, {})
        other = make_clip(Path(tmp) / "other", sw, sh, faces, {"layout_wish": value})
    assert_same_layout_and_plan(plain, other)


@pytest.mark.parametrize("value", ["blurred", "tall", "BLURRED_BACKGROUND"])
def test_hs9_e4_unknown_value_gives_the_same_camera_plan_and_record(tmp_path, value):
    sw, sh = 1920, 1080
    faces = talkers(sw, sh, 4.0)
    plain = make_clip(tmp_path / "plain", sw, sh, faces, {})
    other = make_clip(tmp_path / "other", sw, sh, faces, {"layout_wish": value})
    assert_same_layout_and_plan(plain, other)


def test_hs9_e4_the_wish_in_force_changes_the_fingerprint():
    """Else a job planned without the wish would be taken for one planned with it."""
    assert _fingerprint({"layout_wish": WISH}) != _fingerprint({})


@pytest.mark.parametrize("options,finished", [({"picture_layout": "full"}, False), ({"music_video": True}, False),
                                              ({}, True)], ids=["full", "music", "finished"])
def test_hs9_e4_layout_and_plan_where_the_option_has_no_effect(tmp_path, options, finished):
    sw, sh = 1920, 1080
    plain, wished = both(tmp_path, sw, sh, talkers(sw, sh, 4.0), options, finished=finished)
    assert_same_layout_and_plan(plain, wished)


# --------------------------------------------------------------------------- E4: the plan of the clips

def _plan_job(root: Path, width, height, extra):
    words, at = [], 0.0
    lines = ["We opened box seven on the show tonight.", "Nobody expected what was inside of it.",
             "The whole studio went completely silent.", "Box seven changed the round for everyone."]
    for line in lines:
        for token in line.split():
            words.append({"word": token, "start": round(at, 4), "end": round(at + 0.22, 4), "_seg": 0})
            at += 0.27
        at += 0.1
    end = round(at + 0.5, 3)
    answer = {"sendability": 9, "niche_fit": 9, "payoff_complete": 9, "payoff_sentence": 3, "violates_brief": False,
              "violation_reason": "", "sponsor_read": False, "sensitive_topic": False, "context_card": "",
              "card_adds_info": False, "vo_line": "", "vo_position": "hook"}

    class Client:
        backend, model = "gemini", "fake-model"

        @answers_headlines
        def generate_json(self, prompt, schema, images=None):
            return dict(answer)

    def offline(*_a, **_k):
        raise RuntimeError("offline")

    clip = {"start": 0.0, "end": end, "score": 0.9, "final_score": 0.9, "summary": "box seven", "hook": 9,
            "hook_type": "claim", "funniness": 5, "shock": 7, "curiosity_gap": 8, "value": 6, "self_contained": True,
            "bait_phrases": [], "punchline_index": -1}
    segment = {"start": 0.0, "end": words[-1]["end"], "speaker": 0, "words": words}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(llm_mod, "make_client", lambda *_a, **_k: Client())
        mp.setattr(registry, "ensure", offline)
        media, curves = root / "show.mp4", root / "curves.json"
        media.write_bytes(b"")
        curves.write_text(json.dumps({"rms": [0.1] * 900, "grid_sec": 0.1, "arousal": [0.1] * 900,
                                      "arousal_grid_sec": 0.1}))
        stgs = config.Settings(profile="autoclip", autoclip={"min_length_s": 3.0, "two_layer_share": 0.0, **extra})
        job = queue.create_job("file", str(media), json.dumps(stgs.to_json()))
        prior = {
            "ingest": {"media_path": str(media), "title": "Game Show Live",
                       "probe": {"duration_sec": 90.0, "width": width, "height": height}},
            "asr": {"mode": "speech", "segments": [segment], "word_count": len(words)},
            "diarize": {"segments": [segment]},
            "events": {"timeline": [], "curves_path": str(curves)},
            "candidates": {"candidates": [{"start": 0.0, "end": end, "curve_score": 0.9, "channel_scores": {}}]},
            "score": {"clips": [clip]},
        }
        ctx = queue._StageScopedContext(job=job, settings=stgs, progress=lambda *_a: None,  # noqa: SLF001
                                        stage_name="autoclip", prior=prior)
        return AutoclipStage().run(ctx)


@pytest.mark.parametrize("width,height,extra", [
    (1280, 720, {}), (1080, 1920, {}), (1280, 720, {"picture_layout": "full", "graphics": False}),
    (1080, 1080, {}), (1280, 720, {"music_video": True}),
], ids=["wide", "vertical", "full", "square", "music"])
def test_hs9_e4_the_plan_of_the_clips_does_not_change(tmp_path, width, height, extra):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = _plan_job(tmp_path / "a", width, height, extra)
    wished = _plan_job(tmp_path / "b", width, height, {**extra, "layout_wish": WISH})
    assert plain["order"], plain
    for key in ("order", "units", "rejected"):
        assert plain[key] == wished[key], f"E4: the plan differs in {key!r}"


# --------------------------------------------------------------------------- E4: layout and output, not wide

@pytest.mark.parametrize("sw,sh", [(1080, 1080), (1080, 1920)], ids=["square", "vertical"])
def test_hs9_e4_layout_and_plan_on_a_source_that_is_not_wide(tmp_path, sw, sh):
    plain, wished = both(tmp_path, sw, sh, talkers(sw, sh, 4.0))
    assert_same_layout_and_plan(plain, wished)


def _plain_source(out: Path, w, h, dur=3.0, fps=25):
    subprocess.run([ffmpeg_bin.ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=size={w}x{h}:rate={fps}:duration={dur}", "-f", "lavfi", "-i",
                    f"sine=frequency=330:sample_rate=48000:duration={dur}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)], check=True, timeout=300)
    return out


@pytest.mark.parametrize("sw,sh", [(720, 720), (720, 1280)], ids=["square", "vertical"])
def test_hs9_e4_rendered_pixels_of_a_source_that_is_not_wide_are_unchanged(tmp_path, sw, sh):
    src = _plain_source(tmp_path / "src.mp4", sw, sh)
    plain, wished = both(tmp_path, sw, sh, talkers(sw, sh, 3.0), dur=3.0, media=src, stub_looks=False,
                         fake_render=False)
    a, b = _frames(plain[1]["path"]), _frames(wished[1]["path"])
    assert len(a) == len(b) >= 10
    for n, (x, y) in enumerate(zip(a, b)):
        assert np.abs(x - y).mean() < 0.5, f"E4: the picture differs with the option at {n / 4}s"


# --------------------------------------------------------------------------- E3: only the headline has no place

# NEAR (1134x1080) covers y 446 to 1474. Face boxes in source pixels; a head cut by the top edge has a box that starts
# above the source. Eyebrows to chin of the first covers screen y 335 to about 893, so every headline on top (middle
# 345 to 384) touches it. The second covers about 973 to 1346, so every place in the lower half above the captions
# touches it. The caption strip below y 1346 stays free for a caption (about 103 high).
OVER_THE_TOP = [0, -340, 1134, 460]
OVER_THE_LOWER_HALF = [0, 400, 1134, 945]


def test_hs9_e3_control_with_the_top_free_the_wish_applies(tmp_path):
    sw, sh = NEAR
    traj, record, _ = make_clip(tmp_path, sw, sh, fixed_faces(sw, sh, 4.0, [OVER_THE_LOWER_HALF]),
                                {"layout_wish": WISH}, hook=THREE_LINES)
    assert_whole_width(traj, sw, sh)
    assert record.get("whole_share") == 1.0


def test_hs9_e3_no_clear_place_for_the_headline_gives_the_clip_without_the_wish(tmp_path):
    sw, sh = NEAR
    plain, wished = both(tmp_path, sw, sh, fixed_faces(sw, sh, 4.0, [OVER_THE_TOP, OVER_THE_LOWER_HALF]),
                         hook=THREE_LINES)
    assert_same_clip(plain, wished)


# --------------------------------------------------------------------------- E4: rendered output, wide but no effect

def _rendered(tmp_path, options=None, **kw):
    src = _plain_source(tmp_path / "src.mp4", 1280, 720)
    plain, wished = both(tmp_path, 1280, 720, talkers(1280, 720, 3.0), options, dur=3.0, media=src, stub_looks=False,
                         fake_render=False, **kw)
    a, b = _frames(plain[1]["path"]), _frames(wished[1]["path"])
    assert len(a) == len(b) >= 10
    return [float(np.abs(x - y).mean()) for x, y in zip(a, b)]


def test_hs9_e4_rendered_control_the_wish_in_force_changes_the_picture(tmp_path):
    """Without this the comparisons below could pass because nothing could make them differ."""
    assert min(_rendered(tmp_path)) > 10


@pytest.mark.parametrize("options,kw", [
    ({"picture_layout": "full"}, {}), ({"music_video": True}, {}), ({}, {"mode": "music"}), ({}, {"finished": True}),
], ids=["full", "music-option", "music-source", "finished"])
def test_hs9_e4_rendered_pixels_where_the_wish_has_no_effect(tmp_path, options, kw):
    diffs = _rendered(tmp_path, options, **kw)
    assert max(diffs) < 0.5, f"E4: the picture differs with the option: {[round(d, 2) for d in diffs]}"


# --------------------------------------------------------------------------- HS15 (d) on every wide shape

TWO_LINES = "Nobody expected the seventh box to change everything"


@seed(SEED)
@_prop(60)
@given(half=st.integers(541, 1260), hook=st.sampled_from([ONE_LINE, TWO_LINES, THREE_LINES]),
       fh=st.floats(0.12, 0.3), cy=st.floats(0.22, 0.38), drift=st.floats(0.0, 0.15))
@example(half=541, hook=ONE_LINE, fh=0.15, cy=0.25, drift=0.0)      # just over 1:1
@example(half=648, hook=TWO_LINES, fh=0.15, cy=0.25, drift=0.0)     # 6:5
@example(half=1260, hook=THREE_LINES, fh=0.15, cy=0.25, drift=0.0)  # 21:9
def test_hs9_e2_hs15d_property_captions_in_their_strip_on_every_wide_source(half, hook, fh, cy, drift):
    """HS15 (d) with HS12: the faces end far above the strip, so a place there is clear and every caption is in it."""
    sw, sh = 2 * half, 1080
    with tempfile.TemporaryDirectory() as tmp:
        _, record, _ = make_clip(tmp, sw, sh, talkers(sw, sh, 4.0, fh=fh, cy=cy, drift=drift),
                                 {"layout_wish": WISH}, hook=hook)
    _, captions = boxes_by_kind(record)
    for b in captions:
        assert b[1] >= 1344 - 1 and b[3] <= 1497.6 + 1, f"HS15 (d), {sw}x{sh}: caption outside 1344 to 1497.6: {b}"
