"""WB4 real video queue and Studio render replacement under cp1252 defaults."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from hypothesis import Phase, example, given, seed, settings, strategies as st

from ab_editable_kit import seed_job_folder
from wbkit import app, run_process


def video(path, pattern):
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg and shutil.which("ffprobe"), "WB4 requires ffmpeg and ffprobe on PATH"
    run_process([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        f"{pattern}=size=360x640:rate=4:duration=16", "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path),
    ])
    path.with_suffix(".evidence.json").write_text(json.dumps({
        "clip_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "layers": [{
            "type": "text_info", "name": "hook_overlay", "role": "hook_overlay",
            "adds_info": True, "start_s": 0.0, "end_s": 3.0, "text": "How the colors change",
        }],
    }), encoding="utf-8")


@seed(5104)
@settings(max_examples=1, deadline=None, phases=(Phase.explicit, Phase.generate))
@example(name="José Á😁")
@given(name=st.builds(lambda a, b: f"{a} {b} 50%", st.sampled_from(("José", "Álvaro", "Zoë")),
                      st.sampled_from(("😁", "🎥", "東京"))))
def test_WB4_property_unicode_video_can_be_queued_and_replaced(name):
    with tempfile.TemporaryDirectory(prefix="wb4-") as directory:
        home = Path(directory).resolve() / "home"
        studio = home / "studio"
        job = studio / "jobs" / "studio-render"
        original = job / "clips" / f"{name}.mp4"
        revised = job / "clips" / f"{name} edited.mp4"
        video(original, "testsrc2")
        video(revised, "smptebars")
        seed_job_folder(studio, job.name, source_path=original, render_file=original)
        env = {"WB_CP1252": "1", "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"}
        account = app(home, "account-add", "--platform", "instagram", "--handle", "wb4_creator", **env)
        assert account["ok"], account
        queued = app(home, "clip-queue", "--file", str(original), "--account", account["account"]["id"],
                     "--title", name, **env)
        assert queued["ok"], queued
        assert queued["title"] == name
        copied = Path(queued["path"])
        assert copied.read_bytes() == original.read_bytes()

        seed_job_folder(studio, job.name, source_path=original, render_file=revised)
        reply = app(home, "clip-set", "--id", queued["clip_id"], "--action", "use_edit", **env)
        assert reply["ok"], reply
        assert copied.read_bytes() == revised.read_bytes()
        assert original.read_bytes() != revised.read_bytes()
