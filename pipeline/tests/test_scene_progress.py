"""Finding scene cuts reports progress and still finds the same cuts."""

import subprocess

import pytest

pytest.importorskip("scenedetect")

from publikclip_pipeline.candidates.stage import detect_scenes
from publikclip_pipeline.render import ffmpeg_bin


@pytest.fixture(scope="module")
def three_scenes(tmp_path_factory):
    out = tmp_path_factory.mktemp("scenes") / "v.mp4"
    parts = []
    for color in ("red", "blue", "white"):
        parts += ["-f", "lavfi", "-i", f"color={color}:s=320x180:r=30:d=4"]
    subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-y", "-v", "error", *parts, "-filter_complex",
         "[0][1][2]concat=n=3:v=1:a=0", "-pix_fmt", "yuv420p", str(out)],
        check=True,
    )
    return str(out)


def test_progress_rises_to_the_end_and_cuts_are_the_same(three_scenes):
    seen = []
    cuts = detect_scenes(three_scenes, seen.append)
    assert cuts == detect_scenes(three_scenes)
    assert cuts == pytest.approx([0.0, 4.0, 8.0], abs=0.1)
    assert len(seen) >= 50
    assert seen == sorted(seen)
    assert 0 < seen[0] < 0.05 and 0.97 < seen[-1] <= 1.0
