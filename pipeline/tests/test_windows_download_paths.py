"""WE3: resolve the engine's actual output template with offline yt-dlp."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from hypothesis import Phase, given, seed, settings, strategies as st
import pytest

from publikclip_pipeline.ingest import ytdlp


# Run in the child process so yt-dlp sees the supplied cwd and environment
# with the host OS's path expansion rules. Only the media transfer is faked.
LOCAL_DOWNLOADER = """
from pathlib import Path
import shutil
import sys

from yt_dlp import YoutubeDL, parse_options

args = sys.argv[1:]
if args == ["-U"]:
    sys.exit(0)

parsed = parse_options(["--ignore-config", *args])
with YoutubeDL({**parsed.ydl_opts, "quiet": True}, auto_init=False) as downloader:
    info = {"id": "offline", "title": "Replaced", "ext": "mp4"}
    final = Path(downloader.prepare_filename(info)).resolve()
    pending = Path(downloader.prepare_filename(info, "temp")).resolve()

pending.parent.mkdir(parents=True, exist_ok=True)
pending.write_bytes(b"offline media")
if pending != final:
    final.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(pending, final)
"""


def _check_download(root, folder_name):
    target = root / folder_name / "video.mp4"
    target.parent.mkdir(parents=True)

    binary = root / "yt-dlp"
    popen = subprocess.Popen

    def local_download(argv, *args, **kwargs):
        if Path(argv[0]) == binary:
            argv = [sys.executable, "-c", LOCAL_DOWNLOADER, *argv[1:]]
        return popen(argv, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PUBLIK_WE3_FOLDER", "expanded")
        patch.setattr(ytdlp, "ensure_ytdlp", lambda _progress: binary)
        patch.setattr(subprocess, "Popen", local_download)
        ytdlp.download("https://example.invalid/video", target, lambda *_: None)
    assert target.read_bytes() == b"offline media"


@pytest.mark.parametrize(
    "folder_name",
    ["José & Co (50%)", "Job %(title)s", "100%% ready", "Job %PUBLIK_WE3_FOLDER%"],
    ids=["plain_percent", "title_template", "double_percent", "windows_env_var"],
)
def test_WE3_literal_download_path(tmp_path, folder_name):
    _check_download(tmp_path, folder_name)


@seed(28103)
@settings(max_examples=5, deadline=None, phases=(Phase.generate,))
@given(st.text(alphabet="é9 '%&,;[]()", max_size=8), st.sampled_from(["title", "id", "ext"]))
def test_WE3_generated_download_path(fragment, field):
    with TemporaryDirectory() as temp:
        _check_download(Path(temp), f"Job {fragment} %({field})s (50%)")
