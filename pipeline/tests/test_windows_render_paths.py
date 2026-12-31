"""WE1: render a moving crop and burn a caption through real ffmpeg."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from hypothesis import Phase, given, seed, settings, strategies as st
import pytest

from publikclip_pipeline.captions.ass import FONTS_DIR
from publikclip_pipeline.render import ffmpeg_bin, renderer


ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, Alignment, MarginL, MarginR, MarginV
Style: Default,Anton,180,&H0000FFFF,2,20,20,120
[Events]
Format: Layer, Start, End, Style, Text
Dialogue: 0,0:00:00.25,0:00:00.53,Default,CAPTION
"""


def _check_render(root, name):
    job = root / name
    output = job / "output"
    output.mkdir(parents=True)
    font_dir = job / "fonts"
    font_dir.mkdir()
    font = font_dir / "Anton-Regular.ttf"
    shutil.copyfile(FONTS_DIR / font.name, font)
    captions = job / "caption.ass"
    captions.write_text(ASS, encoding="utf-8")
    source = job / "source.mp4"
    subprocess.run(
        [
            ffmpeg_bin.ffmpeg(), "-v", "error",
            "-f", "lavfi", "-i",
            "color=black:s=144x128:r=12:d=1,drawbox=x=72:y=0:w=72:h=128:color=blue:t=fill",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ],
        check=True, timeout=12,
    )
    left, right = [0, 0, 72, 128], [72, 0, 72, 128]
    trajectory = {"fps": 12, "frames": [left] * 6 + [right] * 6, "cuts": [6]}
    finished = output / "clip.mp4"
    font_logs = []
    run = subprocess.run

    def observe_font_loading(args, *positional, **options):
        # Inspect libass's actual font loading. It can silently fall back if
        # fontsdir is missing, even when subtitles still draw.
        if "-vf" in args and "subtitles=" in args[args.index("-vf") + 1]:
            args = list(args)
            args[args.index("-v") + 1] = "verbose"
            args[-1:-1] = ["-filter_threads", "2", "-threads", "2"]
            result = run(args, *positional, **options)
            diagnostics = result.stderr or ""
            if isinstance(diagnostics, bytes):
                diagnostics = diagnostics.decode("utf-8", errors="replace")
            font_logs.extend(line for line in diagnostics.splitlines() if "Loading font file" in line)
            return result
        return run(args, *positional, **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", observe_font_loading)
        patch.setattr(renderer, "videotoolbox_available", lambda: False)
        # Keep the production filters and 9:16 shape with fewer pixels to encode.
        patch.setattr(renderer, "OUT_W", 270)
        patch.setattr(renderer, "OUT_H", 480)
        renderer.render_clip(
            str(source), finished, 0, 1, trajectory, captions, font_dir,
            src_w=144, src_h=128, source_fps=30, timeout=15,
        )

        info = renderer.verify_output(finished, 1)
    assert info["ok"], info
    assert (info["width"], info["height"]) == (270, 480)
    rgb = subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-i", str(finished), "-an",
         "-vf", "fps=4,scale=135:240", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=12,
    ).stdout
    frame_size = 135 * 240 * 3
    assert len(rgb) == 4 * frame_size

    def yellow(frame):
        return sum(r > 125 and g > 125 and b < 90
                   for r, g, b in zip(frame[::3], frame[1::3], frame[2::3]))

    before, during, _, after = (
        rgb[offset:offset + frame_size] for offset in range(0, len(rgb), frame_size)
    )
    assert yellow(before) < 10
    assert yellow(during) > 100, "caption did not draw yellow glyphs"
    assert yellow(after) < 10
    assert before[2] < 30 and after[2] > 150, "sendcmd did not move the crop"
    assert any(font.as_posix() in line.replace("\\", "/") for line in font_logs), font_logs


@pytest.mark.parametrize("name", [
    "O'Neil", "José & Co (50%)", "a,b;c[d]", 'Quoted "name"',
], ids=["apostrophe", "accent_percent", "filter_punctuation", "double_quote"])
def test_WE1_render_paths(tmp_path, name):
    if os.name == "nt" and '"' in name:
        pytest.skip("Windows forbids double quotes in folder names")
    _check_render(tmp_path.resolve(), name)


@seed(28101)
@settings(max_examples=3, deadline=None, phases=(Phase.generate,))
@given(st.text(alphabet="éÁA9 '%&,;[]()", min_size=1, max_size=8))
def test_WE1_generated_render_paths(fragment):
    with TemporaryDirectory() as temp:
        _check_render(Path(temp).resolve(), f"Home '{fragment} project")
