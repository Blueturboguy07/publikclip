"""Model downloads inside a run (SPEAKERS, LISTEN, DIRECT) retry a dropped
connection or a busy server by themselves, with a wait, before the stage
stops (blind test: a failed run gave no way forward)."""

from __future__ import annotations

import httpx
import pytest

from publikclip_pipeline.models import registry
from publikclip_pipeline.models.registry import DownloadError, ModelSpec


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "home"))


SPEC = ModelSpec(name="t", filename="w.bin", url="https://example.invalid/w.bin", approx_mb=1, label="test model")


def test_a_dropped_connection_is_retried_then_succeeds(monkeypatch):
    tries, waits, lines = [], [], []

    def flaky(spec, dest, progress):
        tries.append(1)
        if len(tries) == 1:
            raise httpx.ReadTimeout("timed out")
        dest.write_bytes(b"ok")

    monkeypatch.setattr(registry, "_download", flaky)
    path = registry.ensure(SPEC, lambda f, m: lines.append(m), sleep=waits.append)
    assert path.read_bytes() == b"ok"
    assert len(tries) == 2 and waits == [registry.RETRY_WAITS_SEC[0]]
    assert "Trying again in 5 s" in lines[0] and "test model" in lines[0]


def test_a_server_error_gives_up_after_the_waits(monkeypatch):
    waits = []

    def busy(spec, dest, progress):
        raise DownloadError("HTTP 503", 503)

    monkeypatch.setattr(registry, "_download", busy)
    with pytest.raises(DownloadError):
        registry.ensure(SPEC, lambda f, m: None, sleep=waits.append)
    assert waits == list(registry.RETRY_WAITS_SEC)


def test_a_missing_file_is_not_retried(monkeypatch):
    waits = []

    def gone(spec, dest, progress):
        raise DownloadError("HTTP 404", 404)

    monkeypatch.setattr(registry, "_download", gone)
    with pytest.raises(DownloadError):
        registry.ensure(SPEC, lambda f, m: None, sleep=waits.append)
    assert waits == []


def test_a_403_from_the_first_server_falls_back_to_the_mirror(monkeypatch):
    seen, lines = [], []

    def by_url(spec, dest, progress):
        seen.append(spec.url)
        if "zenodo" in spec.url:
            raise DownloadError("Model download failed for t: HTTP 403", 403)
        dest.write_bytes(b"ok")

    spec = ModelSpec(
        name="t", filename="w.bin", url="https://zenodo.invalid/w.bin",
        mirrors=("https://github.invalid/w.bin",), label="test model",
    )
    monkeypatch.setattr(registry, "_download", by_url)
    path = registry.ensure(spec, lambda f, m: lines.append(m), sleep=lambda s: None)
    assert path.read_bytes() == b"ok"
    assert seen == ["https://zenodo.invalid/w.bin", "https://github.invalid/w.bin"]
    assert "Trying another server" in lines[0]


def test_every_server_refusing_still_raises(monkeypatch):
    def no(spec, dest, progress):
        raise DownloadError("HTTP 403", 403)

    spec = ModelSpec(name="t", filename="w.bin", url="https://a.invalid/w", mirrors=("https://b.invalid/w",))
    monkeypatch.setattr(registry, "_download", no)
    with pytest.raises(DownloadError):
        registry.ensure(spec, lambda f, m: None, sleep=lambda s: None)


def test_the_panns_mirror_serves_the_pinned_file():
    from publikclip_pipeline.models import specs

    spec = specs.PANNS_CNN14_MAX
    assert spec.sha256 and spec.mirrors and "models-v1" in spec.mirrors[0]
