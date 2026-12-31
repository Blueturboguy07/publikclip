"""An info card drawn under the opening hook is not visible, so it is no originality layer (engine commit 7bd0210)."""
from __future__ import annotations

import json

import pytest

from autoclip import loop
from autoclip.types import ClipRecord

HOOK = {"type": "text_info", "start_s": 0.0, "end_s": 2.4, "text": "Watch this", "adds_info": False, "role": "hook_overlay"}


def card(start, end):
    return {"type": "card", "start_s": start, "end_s": end, "text": "Who he is.", "adds_info": True}


STORY = {"type": "storyline", "start_s": 19.0, "end_s": 26.0, "text": "Two moments.", "adds_info": True}


def make(tmp_path, layers):
    p = tmp_path / "c.mp4"
    p.write_bytes(b"x")
    p.with_suffix(".evidence.json").write_text(json.dumps({"layers": layers}), encoding="utf-8")
    return ClipRecord(id="c", campaign_id="k", source_sha256="s", path=str(p), duration_s=20.0, score=50.0,
                      caption_text="t", originality=["card"])


@pytest.mark.parametrize("layers,visible,hidden", [
    ([HOOK, card(0.0, 2.5)], 0, 1),
    ([HOOK, card(2.9, 6.9)], 1, 0),
    ([HOOK, card(2.4, 6.4)], 1, 0),
    ([card(0.0, 2.5)], 1, 0),
    ([HOOK, card(0.0, 2.5), STORY], 1, 1),
    ([HOOK, {"type": "card", "adds_info": True}], 1, 0),
    ([HOOK], 0, 0),
])
def test_only_a_card_the_viewer_sees_counts(tmp_path, layers, visible, hidden):
    c = make(tmp_path, layers)
    assert loop.originality_layers(c) == visible
    assert loop._info_layers(c) == (visible, hidden)


def test_without_evidence_the_record_decides(tmp_path):
    c = make(tmp_path, [])
    (tmp_path / "c.evidence.json").unlink()
    assert loop.originality_layers(c) == 1


def test_a_clip_whose_only_card_is_hidden_is_held_not_thrown_away(tmp_path):
    from datetime import datetime, timezone

    from autoclip import db
    from autoclip.config import Account, Config
    from conftest import make_campaign

    cfg = Config(home=tmp_path / "h", data_dir=tmp_path / "d")
    cfg.home.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg)
    db.save_campaign(conn, make_campaign(id="k", ends_at=None, score=5.0, status="joined"), status="joined")
    acct = Account(id="ig1", platform="instagram", profile_dir=tmp_path, niche="general")
    now = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)

    def status(layers):
        c = make(tmp_path, layers)
        conn.execute("INSERT OR REPLACE INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) "
                     "VALUES('c','k','s',?,?,50,'ready','2026-12-22T00:00:00+00:00')", (c.path, c.to_json()))
        conn.commit()
        cands, stats = loop.scan_clips(conn, acct, now, mark=True)
        return len(cands), stats["no_layer"], conn.execute("SELECT status FROM clips WHERE id='c'").fetchone()[0]

    assert status([HOOK, card(0.0, 2.5)]) == (0, 1, "ready")
    assert status([HOOK]) == (0, 1, "excluded")
    assert status([HOOK, card(2.9, 6.9)])[0] == 1
