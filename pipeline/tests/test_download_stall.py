"""A video download on a dead line says so, and gives up in minutes, not after ten retries."""

from publikclip_pipeline.ingest import ytdlp


def test_stalled_video_download_says_so_and_retries_three_times(tmp_path, monkeypatch):
    seen: list[tuple[float, str]] = []
    used: list[str] = []

    def fake_run(_bin, args, on_line=None, **_kw):
        used.extend(args)
        on_line("[download]  20.0% of 9.54MiB at 1.00MiB/s ETA 00:07")
        on_line("[download] Got error: read timed out. Retrying (1/3)...")
        (tmp_path / "v.mp4").write_bytes(b"x")
        return ""

    monkeypatch.setattr(ytdlp, "ensure_ytdlp", lambda _p: tmp_path / "yt-dlp")
    monkeypatch.setattr(ytdlp.ffmpeg_bin, "ffmpeg", lambda: str(tmp_path / "ffmpeg"))
    monkeypatch.setattr(ytdlp, "_run", fake_run)
    ytdlp.download("https://example.test/v", tmp_path / "v.mp4", lambda f, m: seen.append((f, m)))

    assert used[used.index("--retries") + 1] == "3"
    assert seen[-1] == (seen[0][0], "The connection stopped. Trying again…")
