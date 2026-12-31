"""WE2: media tools emit UTF-8 independently of the Python text default."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from hypothesis import Phase, given, seed, settings, strategies as st
import pytest

from publikclip_pipeline.ingest.normalize import probe
from publikclip_pipeline.render import ffmpeg_bin, renderer


def _make_video(root, name):
    source = root / (name + ".mp4")
    subprocess.run(
        [ffmpeg_bin.ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
         "color=s=64x96:r=12:d=0.5", "-c:v", "libx264", "-threads", "1", str(source)],
        check=True, timeout=12,
    )
    return source


@seed(28102)
@settings(max_examples=3, deadline=None, phases=(Phase.generate,))
@given(st.text(alphabet="é漢🙂é0 &%'[]", min_size=1, max_size=8))
def test_WE2_generated_probe_filenames(text):
    with TemporaryDirectory() as temp, pytest.MonkeyPatch.context() as patch:
        source = _make_video(Path(temp), f"Á {text} clip")
        # Verify the real probe emits the filename, including the UTF-8 byte
        # 0x81 in Á that strict cp1252 cannot decode.
        raw = subprocess.run(
            [ffmpeg_bin.ffprobe(), "-v", "error", "-show_format", "-of", "json", str(source)],
            capture_output=True, check=True, timeout=10,
        ).stdout
        assert json.loads(raw)["format"]["filename"] == str(source)
        assert b"\xc3\x81" in raw
        patch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
        media = probe(source)
        assert (media.width, media.height, media.fps, media.duration_sec) == (64, 96, 12, 0.5)
        result = renderer.verify_output(source, 0.5)
        assert (result["width"], result["height"], result["duration"]) == (64, 96, 0.5)


def test_WE2_ffmpeg_keeps_utf8_text_with_invalid_diagnostic_byte(tmp_path, monkeypatch):
    source = _make_video(tmp_path, "Á José 漢")
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    # Preserve the real child's bytes and append a malformed diagnostic byte
    # before Python's subprocess text decoder sees it.
    child = """
import subprocess, sys
proc = subprocess.run(sys.argv[1:], capture_output=True)
sys.stdout.buffer.write(proc.stdout)
sys.stderr.buffer.write(proc.stderr + b'\\nDIAGNOSTIC: \\xff\\n')
sys.exit(proc.returncode)
"""
    result = ffmpeg_bin.run(
        [sys.executable, "-c", child, ffmpeg_bin.ffmpeg(), "-hide_banner",
         "-i", str(source), "-f", "null", "-"],
        12, "Reading media diagnostics", capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert source.name in result.stderr
    assert "DIAGNOSTIC:" in result.stderr
