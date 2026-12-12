"""The speech-emotion model must download under the models folder, never
into the working folder (the app's install folder or .app bundle). Found on
a clean Windows machine: after an uninstall, 727 MB stayed in
%LOCALAPPDATA%\\publikclip\\resources\\pipeline\\wav2vec2_checkpoints."""

from pathlib import Path

import numpy as np
from hyperpyyaml import load_hyperpyyaml

from publikclip_pipeline.events import ser

# The model card's hyperparams.yaml, with the class swapped for a dict so the
# test downloads nothing.
CARD_YAML = """
wav2vec2_hub: facebook/wav2vec2-base
wav2vec2: !new:builtins.dict
    source: !ref <wav2vec2_hub>
    output_norm: True
    freeze: True
    save_path: wav2vec2_checkpoints
modules:
    wav2vec2: !ref <wav2vec2>
"""


def test_override_moves_the_wav2vec2_folder_under_the_models_folder(tmp_path):
    cache = tmp_path / "models" / "ser"
    h = load_hyperpyyaml(CARD_YAML, ser._overrides(str(cache)))
    saved = Path(h["modules"]["wav2vec2"]["save_path"])
    assert saved == cache / "wav2vec2_checkpoints"
    assert saved.is_absolute()


def test_loader_gets_the_override(tmp_path, monkeypatch):
    import speechbrain.inference.interfaces as sb_interfaces

    seen = {}

    def fake_foreign_class(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop before any download")

    monkeypatch.setattr(sb_interfaces, "foreign_class", fake_foreign_class)
    cache = tmp_path / "models" / "ser"
    out = ser.arousal_curve_ser(np.zeros(16000, dtype=np.float32), [], str(cache))
    assert out is None  # load failure → DSP fallback, as before
    assert seen["savedir"] == str(cache)
    assert seen["overrides"] == {"wav2vec2": {"save_path": str(cache / "wav2vec2_checkpoints")}}


def test_an_old_copy_in_the_working_folder_moves_under_the_models_folder(tmp_path):
    work = tmp_path / "resources" / "pipeline"
    old = work / "wav2vec2_checkpoints" / "models--facebook--wav2vec2-base"
    old.mkdir(parents=True)
    (old / "blob").write_bytes(b"x")
    cache = tmp_path / "models" / "ser"
    ser._adopt_old_copy(str(cache), workdir=work)
    assert not (work / "wav2vec2_checkpoints").exists()
    assert (cache / "wav2vec2_checkpoints" / "models--facebook--wav2vec2-base" / "blob").read_bytes() == b"x"


def test_an_old_copy_never_replaces_a_new_one(tmp_path):
    work = tmp_path / "w"
    (work / "wav2vec2_checkpoints").mkdir(parents=True)
    cache = tmp_path / "models" / "ser"
    (cache / "wav2vec2_checkpoints").mkdir(parents=True)
    (cache / "wav2vec2_checkpoints" / "keep").write_text("new")
    ser._adopt_old_copy(str(cache), workdir=work)
    assert (cache / "wav2vec2_checkpoints" / "keep").read_text() == "new"
