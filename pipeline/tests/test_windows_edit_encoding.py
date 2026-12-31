"""WE4: desktop and engine edits survive the Windows ANSI text default."""

import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import Phase, given, seed, settings, strategies as st
import pytest

from publikclip_pipeline.edits import store
from publikclip_pipeline.edits.timeline import ClipEdit, Headline


def _cp1252_default(patch):
    open_file = io.open

    def open_with_default(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if encoding in (None, "locale") and "b" not in mode:
            encoding = "cp1252"
        return open_file(file, mode, buffering, encoding, *args, **kwargs)

    patch.setattr(io, "open", open_with_default)


@seed(28104)
@settings(max_examples=5, deadline=None, phases=(Phase.generate,))
@given(st.text(alphabet=st.characters(codec="utf-8", exclude_characters="\u2014"), max_size=28))
def test_WE4_generated_desktop_edit(text):
    # Valid UTF-8 contains both cp1252-decodable mojibake and bytes which
    # strict cp1252 rejects. Also exercise JSON quotes and escaped newlines.
    expected = 'Á José 漢🙂 "Cut"\n' + text
    with TemporaryDirectory() as temp, pytest.MonkeyPatch.context() as patch:
        job = Path(temp)
        default_edit = {
            "caption_preset": None,
            "camera_mode": None,
            "remove_dead_space": False,
            "disabled_cuts": [],
            "overlays": [],
            "audio": [],
        }
        saved = {
            "0": {
                **default_edit, "start": 0, "end": 1,
                "headline": {"enabled": True, "start": 0, "end": 1, "text": expected},
            },
            "3": {**default_edit, "start": 3, "end": 4},
        }
        # Same index-keyed shape and UTF-8 pretty JSON as save_clip_edits.
        app_bytes = json.dumps(saved, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        (job / "clip_edits.json").write_bytes(app_bytes)
        _cp1252_default(patch)

        assert store.has_saved_edit(job, 0)
        assert store.edit_for_clip(job, 0, {"start": 5.0, "end": 6.0}).headline.text == expected
        assert store.load(job)["3"].start == 3.0


def test_WE4_engine_edit_round_trip(tmp_path, monkeypatch):
    _cp1252_default(monkeypatch)
    text = '“José” 漢字 🙂\nNext line'
    store.save(tmp_path, {"2": ClipEdit(0, 1, headline=Headline(text=text, enabled=True))})
    raw = (tmp_path / "clip_edits.json").read_bytes()
    assert json.loads(raw.decode("utf-8"))["2"]["headline"]["text"] == text
    assert store.load(tmp_path)["2"].headline.text == text
