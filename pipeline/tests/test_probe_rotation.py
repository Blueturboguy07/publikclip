"""The probe reports the picture as it is decoded: a 90 degree display rotation swaps width and height."""

import json
import types
from pathlib import Path

import pytest

from publikclip_pipeline.ingest import normalize


def _probe(monkeypatch, **extra):
    info = {"format": {"duration": "10"}, "streams": [{
        "codec_type": "video", "codec_name": "h264", "width": 1320, "height": 2868,
        "avg_frame_rate": "60/1", "r_frame_rate": "60/1", **extra}]}
    monkeypatch.setattr(normalize, "_run", lambda *a, **k: types.SimpleNamespace(stdout=json.dumps(info)))
    p = normalize.probe(Path("x.mov"))
    return p.width, p.height


@pytest.mark.parametrize("extra", [
    {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90}]},
    {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]},
    {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 270}]},
    {"tags": {"rotate": "90"}},
])
def test_a_quarter_turn_swaps_width_and_height(monkeypatch, extra):
    assert _probe(monkeypatch, **extra) == (2868, 1320)


@pytest.mark.parametrize("extra", [
    {}, {"side_data_list": [{"rotation": 180}]}, {"side_data_list": [{"rotation": 0}]}, {"tags": {"rotate": "x"}},
])
def test_other_streams_keep_their_size(monkeypatch, extra):
    assert _probe(monkeypatch, **extra) == (1320, 2868)
