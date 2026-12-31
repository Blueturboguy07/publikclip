"""Post quality loop: cases added for planted faults the other test_pq_*.py files let through (rules in
docs/POST_QUALITY.md)."""
from __future__ import annotations

import json

import pytest

import pqkit as K
from conftest import make_campaign
from pqkit import NOW, add_post, clip_record, pq, reading, rec, rows

HOOK_MIX = ["bold_claim"] * 8 + ["curiosity_gap"] * 2 + ["visual_shock"] * 2


@pytest.fixture
def env(make_env):
    e = make_env(K.ACCOUNTS)
    K.campaign(e.conn)
    return e


def test_PQ2_a_table_made_before_views_still_takes_a_read(env):
    """Third round: readings gain the column `views`; a database from the first version has to keep working."""
    from autoclip import db

    pid = add_post(env.conn, age_h=60)
    env.conn.execute("DROP TABLE post_quality")
    env.conn.execute("CREATE TABLE post_quality(post_id INTEGER NOT NULL, read_at TEXT NOT NULL, age_h REAL, "
                     "shown INTEGER, stayed_pct REAL, avg_view_s REAL, avg_viewed_pct REAL, curve_json TEXT, "
                     "source TEXT, error TEXT, PRIMARY KEY(post_id, read_at))")
    env.conn.commit()
    conn = db.connect(env.cfg)
    pq().record_read(conn, pid, {**reading(stayed=80, viewed=90), "views": 321}, NOW)
    r = rows(conn, pid)[0]
    assert (r["views"], r["stayed_pct"]) == (321, 80.0)


def test_PQ6_once_posts_are_read_the_old_hook_mix_gives_way_to_the_default(env):
    """PQ5, PQ6: hooks are learned from q, and with too few posts the default stays. A mix learned before from dollars
    and views must then not reach the engine."""
    from autoclip import clip

    env.conn.execute("INSERT INTO learn_policy(key,value,updated_at) VALUES('hook_archetypes',?,?)",
                     (json.dumps(HOOK_MIX), NOW.isoformat()))
    env.conn.commit()
    c = make_campaign(id="cr-next", platforms=["youtube"], cpm_by_platform={"youtube": 3.0})
    assert clip.build_options(env.conn, env.cfg, c).get("hook_archetypes") == HOOK_MIX, "setup: the old mix is used"
    rec(env.conn, add_post(env.conn, age_h=60, views=500), NOW, stayed=80, viewed=90)
    assert "hook_archetypes" not in clip.build_options(env.conn, env.cfg, c)


def test_PQ9_a_hook_outside_the_known_ones_is_unknown(env):
    from autoclip import db

    clip_record(env.conn, "odd", hook="made_up_hook", caption="made_up_style")
    got = pq().traits(db.get_clip(env.conn, "odd"))
    assert (got["hook_archetype"], got["caption_preset"]) == (None, None)


@pytest.mark.parametrize("on", [True, False])
def test_PQ9_the_writer_of_a_hook_line_is_asked_for_an_open_question(env, monkeypatch, on):
    from autoclip import briefjudge, captioncheck, db

    prompts = []

    def model(cfg, prompt, fields, **kw):  # the bot's own model, faked at its one call
        prompts.append(prompt)
        return {"rows": [{"number": 1, "title": "He opened the envelope and then stopped",
                          "caption": "He opened the envelope and then stopped"}]}

    monkeypatch.setattr(briefjudge, "_call", model)
    env.cfg.settings = {**(env.cfg.settings or {}), "quality": {"enabled": on}}
    clip_record(env.conn, "new")
    captioncheck.rewritten(env.conn, env.cfg, db.get_clip(env.conn, "new"), db.get_campaign(env.conn, "cr-1"),
                           words="he opened the envelope and then he stopped reading the letter")
    assert prompts, "setup: the writer was asked"
    assert ("question" in prompts[0].lower()) is on


@pytest.mark.parametrize("broken", ["account", "database"])
def test_PQ11_a_fault_inside_choose_gives_the_clips_back_in_the_given_order(env, monkeypatch, broken):
    from autoclip import db

    for cid in ("a", "b", "c"):
        clip_record(env.conn, cid)
    clips = [db.get_clip(env.conn, cid) for cid in ("c", "a", "b")]
    conn = env.conn
    if broken == "account":
        def boom(*a, **k):
            raise RuntimeError("accounts unreadable")

        monkeypatch.setattr(type(env.cfg), "account", boom)
    else:
        conn = db.connect(env.cfg)
        conn.close()
    assert pq().choose(conn, env.cfg, "yt1", clips, NOW) == clips
