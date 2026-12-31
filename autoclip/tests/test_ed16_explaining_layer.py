"""ED16 acceptance tests through the same app commands the editor calls."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from ab_editable_kit import make_real_mp4
from autoclip import cli

pytestmark = pytest.mark.allow_ffmpeg


def app(capsys, *args: str) -> dict:
    assert cli.main(["app", *args]) == 0
    return json.loads(capsys.readouterr().out)


SFX = {"type": "sfx", "start_s": 0.0, "end_s": 1.0, "adds_info": True}
NAMED_SFX = {"type": "sfx", "name": "whoosh_in", "start_s": 0.0, "end_s": 1.0, "adds_info": True}
MUSIC = {"type": "music", "start_s": 0.0, "end_s": 4.0, "adds_info": True}
NAMED_MUSIC = {"type": "music", "name": "steady_bed", "start_s": 0.0, "end_s": 4.0, "adds_info": True}
HEADLINE = {
    "type": "text_info",
    "role": "hook_overlay",
    "text": "Why the bridge moves",
    "start_s": 0.0,
    "end_s": 4.0,
    "adds_info": True,
}
CARD = {"type": "card", "text": "Built in 1924", "start_s": 1.0, "end_s": 3.0, "adds_info": True}
NARRATION = {"type": "vo", "start_s": 1.0, "end_s": 3.0, "adds_info": True}
GRAPHIC = {"type": "graphic", "start_s": 1.0, "end_s": 3.0, "adds_info": True}


@pytest.fixture(scope="module")
def sample_mp4(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("ed16_media")
    return make_real_mp4(root / "bridge.mp4", width=144, height=256, duration_s=4)


def _setup_bot(tmp_path: Path, monkeypatch, capsys) -> str:
    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path / "bot"))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(tmp_path / "studio"))
    account = app(capsys, "account-add", "--platform", "instagram", "--handle", "@bridge.archive")
    assert account["ok"], account
    return str(account["account"]["id"])


def _assert_refused(result: dict, before: list, after: list, bot_home: Path) -> None:
    failures: list[str] = []
    if result.get("ok"):
        failures.append(f"accepted a clip without an explaining layer: {result}")
    if after != before or list(bot_home.rglob("*.mp4")):
        failures.append("a refused clip was queued")
    if "headline tab" not in str(result.get("error") or "").lower():
        failures.append(f"refusal did not name the Headline tab: {result.get('error')!r}")
    assert not failures, "; ".join(failures)


@pytest.mark.parametrize(
    ("layers", "accept"),
    [
        pytest.param([], False, id="no-layers"),
        pytest.param([SFX], False, id="effects-only"),
        pytest.param([NAMED_SFX], False, id="named-effect-only"),
        pytest.param([MUSIC], False, id="music-only"),
        pytest.param([NAMED_MUSIC], False, id="named-music-only"),
        pytest.param([SFX, MUSIC], False, id="effects-and-music"),
        pytest.param([SFX, {**HEADLINE, "adds_info": False}], False, id="decorative-headline-and-effects"),
        pytest.param([MUSIC, {**CARD, "adds_info": False}], False, id="decorative-card-and-music"),
        pytest.param(
            [
                SFX,
                {**HEADLINE, "adds_info": False},
                {"type": "card", "text": "Hidden by hook", "start_s": 0.5, "end_s": 2.0, "adds_info": True},
            ],
            False,
            id="hidden-card-and-effects",
        ),
        pytest.param([HEADLINE], True, id="headline"),
        pytest.param([SFX, HEADLINE], True, id="headline-with-effects"),
        pytest.param([MUSIC, HEADLINE], True, id="headline-with-music"),
        pytest.param([CARD], True, id="card"),
        pytest.param([SFX, MUSIC, CARD], True, id="card-with-effects-and-music"),
        pytest.param([NARRATION], True, id="narration"),
        pytest.param([SFX, MUSIC, NARRATION], True, id="narration-with-effects-and-music"),
        pytest.param([GRAPHIC], True, id="graphic"),
        pytest.param([SFX, MUSIC, GRAPHIC], True, id="graphic-with-effects-and-music"),
    ],
)
def test_ed16_send_to_bot_requires_an_explaining_layer(
    tmp_path: Path, sample_mp4: Path, monkeypatch, capsys, layers: list[dict], accept: bool
) -> None:
    account_id = _setup_bot(tmp_path, monkeypatch, capsys)
    video = tmp_path / "bridge.mp4"
    shutil.copy2(sample_mp4, video)
    video.with_suffix(".evidence.json").write_text(
        json.dumps({"clip_sha256": hashlib.sha256(video.read_bytes()).hexdigest(), "layers": layers}),
        encoding="utf-8",
    )

    before = (app(capsys, "status")["desk"] or {}).get("stored_clips", [])
    result = app(
        capsys,
        "clip-queue",
        "--file",
        str(video),
        "--account",
        account_id,
        "--title",
        "How a bridge moves",
    )
    after = (app(capsys, "status")["desk"] or {}).get("stored_clips", [])

    if accept:
        assert result["ok"] is True, result
        added = {clip["clip_id"] for clip in after} - {clip["clip_id"] for clip in before}
        assert added == {result["clip_id"]}
    else:
        _assert_refused(result, before, after, tmp_path / "bot")


def test_ed16_clip_without_record_file_is_refused(tmp_path: Path, sample_mp4: Path, monkeypatch, capsys) -> None:
    account_id = _setup_bot(tmp_path, monkeypatch, capsys)
    video = tmp_path / "bridge.mp4"
    shutil.copy2(sample_mp4, video)

    before = (app(capsys, "status")["desk"] or {}).get("stored_clips", [])
    result = app(
        capsys,
        "clip-queue",
        "--file",
        str(video),
        "--account",
        account_id,
        "--title",
        "How a bridge moves",
    )
    after = (app(capsys, "status")["desk"] or {}).get("stored_clips", [])
    _assert_refused(result, before, after, tmp_path / "bot")
