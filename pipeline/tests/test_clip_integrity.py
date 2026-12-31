"""FILE-2, FILE-4, FILE-5 and FILE-6 at the CLI and timeline boundaries."""

import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from publikclip_pipeline.edits import render_clip
from publikclip_pipeline.edits.render_clip import context_for_clip
from test_restyle_cancel import CLIPS, N, Studio

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Studio uses POSIX process groups")


def legacy(studio, *, settings=True, age=1):
    """Old releases kept the camera paths only in the DIRECT checkpoint."""
    render = studio.dir / "render.json"
    camera = studio.dir / "camera.json"
    clips = json.loads(render.read_text())
    direct = json.loads(camera.read_text())
    for key in ("camera_settings", "trajectories"):
        clips["data"].pop(key, None)
    direct["created_at"] = clips["created_at"] - age
    if not settings:
        direct["data"].pop("camera_settings", None)
    camera.write_text(json.dumps(direct))
    render.write_text(json.dumps(clips))
    return direct["data"]


def check_change(studio, old, target, stop, index):
    paths = {i: Path(p).read_bytes() for i, p in old["trajectories"].items()}
    saved = json.loads(paths[str(index)])
    expected = {key: saved[key] for key in ("fps", "frames")}
    assert expected["frames"]
    # Record the camera commands from an independent, uninterrupted edit.
    kept = studio.keep()
    studio.ran_well(studio.edit(index))
    commands = studio.opened()["clips"][index]["camera"]
    assert commands
    studio.back_to(kept)
    before = studio.opened()
    studio.restyle("beast", target, stop=stop)
    assert studio.cancelled, studio.says()
    assert studio.opened() == before
    for i, path in old["trajectories"].items():
        assert Path(path).read_bytes() == paths[i]
    assert context_for_clip(studio.dir, index)["trajectory"] == expected
    studio.ran_well(studio.edit(index))
    assert studio.opened()["clips"][index]["camera"] == commands
    assert context_for_clip(studio.dir, index)["trajectory"] == expected
    if "camera_settings" in old:
        # A subsequent edit with new bounds must still direct with the old style.
        start, end = CLIPS[index]
        studio.ran_well(studio.edit(index, start=start + 1, end=end - 1))
        redirected = studio.opened()["clips"][index]["camera"]
        studio.back_to(kept)
        studio.ran_well(studio.edit(index, start=start + 1, end=end - 1))
        assert redirected == studio.opened()["clips"][index]["camera"]


@pytest.mark.parametrize("settings,age", [(True, 0), (False, 1)])
def test_file_5_edit_after_direct_finishes(tmp_path, settings, age):
    studio = Studio(tmp_path, "classic", "pan")
    old = legacy(studio, settings=settings, age=age)
    check_change(studio, old, "cut", {"clip": 2, "how": "hang"}, 2)


def test_file_5_generated_older_sessions(tmp_path):
    dice = random.Random(1223)
    for case in range(6):
        mode, target = dice.sample(["cut", "pan"], 2)
        studio = Studio(tmp_path / str(case), dice.choice(["classic", "minimal"]), mode)
        old = legacy(studio, settings=dice.choice([True, False]), age=dice.randrange(4))
        k = dice.randint(1, N)
        stop = {"look": k} if case % 2 else {"clip": k, "how": "hang"}
        check_change(studio, old, target, stop, dice.randrange(N))


@pytest.mark.parametrize("problem", ["damaged", "newer", "missing"])
def test_file_4_untrusted_camera_cannot_relabel_old_clips(tmp_path, problem):
    studio = Studio(tmp_path, "classic", "cut")
    before = studio.opened()
    # A different, unfinished run left a pan checkpoint beside the cut clips.
    studio.restyle("classic", "pan", stop={"clip": 1, "how": "hang"})
    assert studio.cancelled
    legacy(studio, age=-1)
    camera = studio.dir / "camera.json"
    if problem == "damaged":
        camera.write_text('{"data":')
    if problem == "missing":
        camera.unlink()
    studio.restyle("beast", "cut", stop={"clip": 2, "how": "hang"})
    assert studio.cancelled, studio.says()
    assert studio.opened() == before
    render = json.loads((studio.dir / "render.json").read_text())["data"]
    assert "trajectories" not in render and "camera_settings" not in render
    studio.ran_well(studio.restyle("classic", "pan"))
    assert studio.opened() == Studio(tmp_path / "reference", "classic", "pan").opened()


@pytest.mark.parametrize("stream", ["video", "audio", "both"])
def test_file_6_file_2_edit_replaces_only_with_complete_media(tmp_path, stream):
    ffmpeg, probe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not probe:
        pytest.skip("needs real ffmpeg and ffprobe")
    studio = Studio(tmp_path, "classic", "cut")
    output = json.loads((studio.dir / "render.json").read_text())["data"]["outputs"][0]
    clip = Path(output["path"])
    subprocess.run([
        ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=blue:s=32x32:r=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000", "-t", str(CLIPS[0][1]),
        "-c:v", "mpeg4", "-c:a", "aac", str(clip),
    ], check=True, timeout=60)
    before = clip.read_bytes()
    # Let the real encoder finish successfully, selecting only the requested tracks.
    # Keep Studio's capability checks and use real ffprobe for the resulting file.
    tool = studio.tools / "ffmpeg"
    tool.rename(studio.tools / "capabilities")
    (studio.tools / "ffprobe").unlink()
    (studio.tools / "ffprobe").symlink_to(probe)
    result = tmp_path / "encoded.mp4"
    flags = {"video": ["-an"], "audio": ["-vn"], "both": []}[stream]
    tool.write_text(f"""#!{sys.executable}
import os, shutil, subprocess, sys
if not sys.argv[-1].endswith(".mp4"):
    os.execv({str(studio.tools / 'capabilities')!r}, sys.argv)
subprocess.run([{ffmpeg!r}, '-v', 'error', '-y', '-i', {str(clip)!r},
                *{flags!r}, '-c', 'copy', '-metadata', 'title=edited', sys.argv[-1]], check=True)
shutil.copyfile(sys.argv[-1], {str(result)!r})
""")
    tool.chmod(0o755)
    code = studio.edit(0)
    assert result.exists(), studio.says()
    info = json.loads(subprocess.check_output([
        probe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(result)
    ]))
    assert abs(float(info["format"]["duration"]) - CLIPS[0][1]) < 1
    tracks = {s["codec_type"] for s in info["streams"]}
    if stream == "both":
        assert tracks == {"video", "audio"}
        studio.ran_well(code)
        assert clip.read_bytes() == result.read_bytes() != before
    else:
        assert tracks == {stream}
        assert clip.read_bytes() == before, studio.says()
        assert code != 0 and '"ok": false' in studio.says(), studio.says()


def test_file_2_short_clip_edit_does_not_replace_the_completed_clip(tmp_path):
    studio = Studio(tmp_path, "classic", "cut")
    checkpoint = studio.dir / "render.json"
    before = checkpoint.read_bytes()
    clip = Path(json.loads(before)["data"]["outputs"][0]["path"])
    previous_bytes = clip.read_bytes()

    code = studio.edit(0, how={"clip": 1, "how": "short"})

    assert code != 0, studio.says()
    assert '"ok": false' in studio.says()
    assert clip.read_bytes() == previous_bytes
    assert checkpoint.read_bytes() == before
    assert not list(clip.parent.glob(".*.tmp.mp4"))


def test_ed14_locked_clip_keeps_the_previous_video_and_cleans_up(tmp_path, monkeypatch):
    studio = Studio(tmp_path, "classic", "cut")
    checkpoint = studio.dir / "render.json"
    previous_checkpoint = checkpoint.read_bytes()
    clip = Path(json.loads(previous_checkpoint)["data"]["outputs"][0]["path"])
    previous_video = clip.read_bytes()
    (studio.tools / "stop.json").write_text("{}")
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(studio.home))
    monkeypatch.setenv("PUBLIKCLIP_FFMPEG", str(studio.tools / "ffmpeg"))
    monkeypatch.setenv("PATH", os.environ["PATH"])

    replace = os.replace
    attempted = []

    def replace_with_locked_clip(source, destination, *args, **kwargs):
        if clip not in (Path(source), Path(destination)):
            return replace(source, destination, *args, **kwargs)
        if Path(destination) == clip:
            attempted.append(Path(source))
        assert Path(source).is_file()
        assert clip.read_bytes() == previous_video
        raise PermissionError("viewer is holding the clip open")

    from publikclip_pipeline.render import ffmpeg_bin

    ffmpeg_bin.resolve.cache_clear()
    monkeypatch.setattr(os, "replace", replace_with_locked_clip)
    monkeypatch.setattr(render_clip, "REPLACE_WAIT_S", 1.0)
    try:
        with pytest.raises(RuntimeError, match="player has it open"):
            render_clip.render_clip_edit(studio.dir, 0, lambda *_args: None)
    finally:
        ffmpeg_bin.resolve.cache_clear()

    assert len(attempted) > 1  # a player that lets go in time does not cost the render
    temporary, = set(attempted)
    assert not temporary.exists()
    assert clip.read_bytes() == previous_video
    assert checkpoint.read_bytes() == previous_checkpoint


def test_edited_clip_burns_visible_caption_pixels(tmp_path, monkeypatch):
    from publikclip_pipeline.render import ffmpeg_bin, renderer

    ffmpeg_bin.resolve.cache_clear()
    if not ffmpeg_bin.supports_captions():
        pytest.skip("requires ffmpeg with libass")

    tool = ffmpeg_bin.ffmpeg()
    studio = Studio(tmp_path, "classic", "cut")
    source = studio.tmp / "talk.mp4"
    subprocess.run([
        tool, "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=1920x1080:r=4",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000",
        "-t", "14", "-c:v", "libx264", "-c:a", "aac", str(source),
    ], check=True, timeout=40)
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(studio.home))
    monkeypatch.setenv("PATH", os.environ["PATH"])
    monkeypatch.setattr(renderer, "OUT_W", 270)
    monkeypatch.setattr(renderer, "OUT_H", 480)
    monkeypatch.setattr(renderer, "videotoolbox_available", lambda: False)

    result = render_clip.render_clip_edit(studio.dir, 0, lambda *_args: None)
    frame = subprocess.check_output([
        tool, "-v", "error", "-ss", "1", "-i", result["path"],
        "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
    ], timeout=30)
    assert len(frame) == 270 * 480
    assert sum(pixel > 175 for pixel in frame) >= 25, "caption glyphs should be visible over the black picture"


def test_file_4_second_stop_keeps_the_published_camera(tmp_path):
    studio = Studio(tmp_path, "classic", "cut")
    before = studio.opened()
    render = studio.dir / "render.json"

    def published():
        data = json.loads(render.read_text())["data"]
        return data, {p: Path(p).read_bytes() for p in data["trajectories"].values()}

    original = published()
    for mode in ("pan", "cut"):
        studio.restyle("beast", mode, stop={"clip": 3, "how": "hang"})
        assert studio.cancelled, studio.says()
        assert published() == original
        assert studio.opened() == before


def test_file_5_stop_during_checkpoint_write(tmp_path, monkeypatch):
    from publikclip_pipeline.jobs.queue import note_camera_of_clips

    studio = Studio(tmp_path, "classic", "pan")
    legacy(studio)
    render = studio.dir / "render.json"
    before = render.read_bytes()
    write = Path.write_text

    def interrupted(path, text, *args, **kwargs):
        write(path, text[:len(text) // 2], *args, **kwargs)
        raise InterruptedError("cancel during write")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", interrupted)
        try:
            note_camera_of_clips(studio.dir)
        except InterruptedError:
            pass
    assert render.read_bytes() == before
    trajectory = context_for_clip(studio.dir, 0)["trajectory"]
    assert trajectory["frames"]
    studio.ran_well(studio.edit(0))
    assert context_for_clip(studio.dir, 0)["trajectory"] == trajectory


def test_file_4_file_5_older_session_previously_restyled(tmp_path):
    """The original job settings say cut, but the published clips now pan."""
    studio = Studio(tmp_path, "classic", "cut")
    studio.ran_well(studio.restyle("minimal", "pan"))
    old = legacy(studio)
    check_change(studio, old, "cut", {"clip": N, "how": "hang"}, 1)
