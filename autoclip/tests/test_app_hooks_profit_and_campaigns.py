"""CLI tests for App Hooks AH1 (profit-get), AH2 (profit-set), and AH3 (campaign-joined).

Written strictly from docs/INVARIANTS.md (AH1 to AH3), ux-contract.md, and CONTRACT-NOTES.md.
"""
from __future__ import annotations

import yaml
from pathlib import Path

import abkit
import apphookkit as kit
from autoclip import config, db


EXPECTED_PROFILES = ["max", "steady", "bold", "wins"]
RANKING_REQUIRED_KEYS = {
    "key",
    "id",
    "title",
    "source",
    "joined",
    "rank",
    "usd_per_clip",
    "state",
    "measured",
    "needed",
    "reason",
}


# ---------------------------------------------------------------------------
# AH1: profit-get
# ---------------------------------------------------------------------------


def test_ah1_profit_get_includes_joined_and_open_unjoined_and_null_unknowns(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-joined", source="contentrewards", title="Joined CR", status="joined")
        kit.seed_campaign(conn, cid="clip-open", source="clipster", title="Open Clipster", status="open")
        kit.seed_campaign(conn, cid="vyro-picked", source="vyro", title="Picked Vyro", status="picked")
        kit.seed_campaign(conn, cid="cr-done", source="contentrewards", title="Done CR", status="done")
        kit.seed_campaign(conn, cid="cr-gated", source="contentrewards", title="Gated CR", status="gated")
    finally:
        conn.close()

    before = kit.snapshot_tree(home)
    res1 = kit.run_hook(home, ["profit-get"])
    after = kit.snapshot_tree(home)
    kit.assert_tree_unchanged(before, after, "profit-get read-only")

    assert res1["ok"] is True
    assert res1["enabled"] is True
    assert res1["profile"] == "steady"
    assert res1["profiles"] == EXPECTED_PROFILES

    ranking = res1["ranking"]
    assert isinstance(ranking, list)
    by_id = {row["id"]: row for row in ranking}
    assert "cr-joined" in by_id
    assert "clip-open" in by_id
    assert "vyro-picked" in by_id
    assert "cr-done" not in by_id
    assert "cr-gated" not in by_id

    assert by_id["cr-joined"]["joined"] is True
    assert by_id["clip-open"]["joined"] is False
    assert by_id["vyro-picked"]["joined"] is False

    for cid in ("cr-joined", "clip-open", "vyro-picked"):
        row = by_id[cid]
        assert RANKING_REQUIRED_KEYS.issubset(row.keys())
        assert row["key"] == kit.campaign_key(cid)
        # No profit scores were seeded, so unknown numeric values must be null, never 0.
        for num_field in ("rank", "usd_per_clip", "measured"):
            assert row[num_field] is None, f"{cid}.{num_field} should be None when unknown, got {row[num_field]!r}"

    # Repeat call returns the exact same state.
    res2 = kit.run_hook(home, ["profit-get"])
    assert res2 == res1


def test_ah1_profit_get_empty_new_home_creates_nothing(tmp_path: Path):
    home = tmp_path / "never-created-home"
    assert not home.exists()
    res = kit.run_hook(home, ["profit-get"])
    assert res["ok"] is True
    assert res["profiles"] == EXPECTED_PROFILES
    assert res["ranking"] == []
    assert not home.exists(), "profit-get must never create AUTOCLIP_HOME or state.db"


def test_ah1_profit_get_while_loop_holds_lock_and_when_db_locked_and_bad_args(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-1", source="contentrewards", status="open")
    finally:
        conn.close()

    with abkit.hold_loop_lock(home / "loop.lock"):
        res = kit.run_hook(home, ["profit-get"])
        assert res["ok"] is True
        assert any(r["id"] == "cr-1" for r in res["ranking"])

    with kit.hold_db_write_lock(home / "state.db"):
        res_locked = kit.run_hook(home, ["profit-get"])
        assert res_locked["ok"] is False
        assert res_locked["code"] == "db_locked"

    bad = kit.run_hook(home, ["profit-get", "--bogus-flag"])
    assert bad["ok"] is False
    assert bad["code"] == "bad_args"


# ---------------------------------------------------------------------------
# AH2: profit-set
# ---------------------------------------------------------------------------


def test_ah2_profit_set_persists_yaml_comments_and_db_kv_idempotently(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    res = kit.run_hook(home, ["profit-set", "--profile", "bold", "--enabled", "false"])
    assert res["ok"] is True
    assert res["profile"] == "bold"
    assert res["enabled"] is False

    # Comments and unrelated keys survive in accounts.yaml.
    raw_yaml = (home / "accounts.yaml").read_text(encoding="utf-8")
    assert kit.YAML_COMMENT_HEADER.strip() in raw_yaml
    assert kit.YAML_COMMENT_INLINE.strip() in raw_yaml
    assert f"{kit.UNRELATED_KEY_NAME}: {kit.UNRELATED_KEY_VALUE}" in raw_yaml
    parsed = yaml.safe_load(raw_yaml)
    assert parsed["settings"]["custom_nested_keep"] == "preserve-me-42"
    assert parsed["settings"]["profit"]["profile"] == "bold"
    assert parsed["settings"]["profit"]["enabled"] is False

    # state.db kv updated for running loop pickup.
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        rows = dict(conn.execute("SELECT key, value FROM kv WHERE key IN ('profit:profile','profit:off')").fetchall())
        assert rows.get("profit:profile") == "bold"
        assert rows.get("profit:off") == "1"
    finally:
        conn.close()

    # profit-get immediately reflects the saved values.
    got = kit.run_hook(home, ["profit-get"])
    assert got["ok"] is True
    assert got["profile"] == "bold"
    assert got["enabled"] is False

    # Repeat call is idempotent.
    rep = kit.run_hook(home, ["profit-set", "--profile", "bold", "--enabled", "false"])
    assert rep["ok"] is True
    assert rep["profile"] == "bold"
    assert rep["enabled"] is False

    # Re-enable with another profile.
    res2 = kit.run_hook(home, ["profit-set", "--profile", "wins", "--enabled", "true"])
    assert res2["ok"] is True
    assert res2["profile"] == "wins"
    assert res2["enabled"] is True
    conn = db.connect(config.load(home))
    try:
        rows = dict(conn.execute("SELECT key, value FROM kv WHERE key IN ('profit:profile','profit:off')").fetchall())
        assert rows.get("profit:profile") == "wins"
        assert rows.get("profit:off") == "0"
    finally:
        conn.close()


def test_ah2_profit_set_validation_refuses_without_writing_and_db_locked_is_atomic(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    before = kit.snapshot_tree(home)

    # Missing all flags -> bad_args.
    r_empty = kit.run_hook(home, ["profit-set"])
    assert r_empty["ok"] is False
    assert r_empty["code"] == "bad_args"

    # Unknown profile -> invalid_profile.
    r_prof = kit.run_hook(home, ["profit-set", "--profile", "turbo"])
    assert r_prof["ok"] is False
    assert r_prof["code"] == "invalid_profile"

    # Bad enabled bool -> refuses without writing.
    r_bool = kit.run_hook(home, ["profit-set", "--enabled", "maybe"])
    assert r_bool["ok"] is False

    kit.assert_tree_unchanged(before, kit.snapshot_tree(home), "profit-set invalid calls")

    # Busy state.db -> db_locked without half-saving accounts.yaml.
    yaml_before = (home / "accounts.yaml").read_bytes()
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["profit-set", "--profile", "max", "--enabled", "false"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"
    assert (home / "accounts.yaml").read_bytes() == yaml_before


def test_ah2_profit_set_on_empty_new_home_and_running_loop_uses_new_value(tmp_path: Path):
    # Empty new home without state.db still writes settings cleanly.
    empty_home = tmp_path / "fresh-home"
    r_fresh = kit.run_hook(empty_home, ["profit-set", "--profile", "max", "--enabled", "true"])
    assert r_fresh["ok"] is True
    assert r_fresh["profile"] == "max"
    assert r_fresh["enabled"] is True
    got_fresh = kit.run_hook(empty_home, ["profit-get"])
    assert got_fresh["ok"] is True
    assert got_fresh["profile"] == "max"
    assert got_fresh["enabled"] is True

    # Running loop pickup: while loop.lock is held, update profit-set and verify the next loop pass reads it.
    home = tmp_path / "loop-home"
    cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-live-1", source="contentrewards", status="joined")
    finally:
        conn.close()

    with abkit.hold_loop_lock(home / "loop.lock"):
        r_set = kit.run_hook(home, ["profit-set", "--profile", "max", "--enabled", "false"])
        assert r_set["ok"] is True

    # Next pass: profit engine reads state.db kv without requiring a process restart.
    from autoclip.profit import store as profit_store

    conn = db.connect(cfg)
    try:
        assert profit_store.profile(conn, cfg) == "max"
        assert profit_store.enabled(conn, cfg) is False
    finally:
        conn.close()

    r_on = kit.run_hook(home, ["profit-set", "--profile", "bold", "--enabled", "true"])
    assert r_on["ok"] is True
    conn = db.connect(cfg)
    try:
        assert profit_store.profile(conn, cfg) == "bold"
        assert profit_store.enabled(conn, cfg) is True
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AH3: campaign-joined
# ---------------------------------------------------------------------------


def test_ah3_campaign_joined_clipster_and_vyro_by_id_and_key_idempotent(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="clipster-101", source="clipster", title="Clipster Show", status="open")
        kit.seed_campaign(conn, cid="vyro-202", source="vyro", title="Vyro Show", status="open")
    finally:
        conn.close()

    # Join Clipster by raw id.
    r1 = kit.run_hook(home, ["campaign-joined", "--id", "clipster-101"])
    assert r1["ok"] is True

    # Repeat call on already-joined Clipster campaign succeeds idempotently with already_joined=True.
    r1_rep = kit.run_hook(home, ["campaign-joined", "--id", "clipster-101"])
    assert r1_rep["ok"] is True
    assert r1_rep.get("already_joined") is True

    # Join Vyro by public campaign_key (c_<16hex>).
    vyro_key = kit.campaign_key("vyro-202")
    r2 = kit.run_hook(home, ["campaign-joined", "--id", vyro_key])
    assert r2["ok"] is True

    r2_rep = kit.run_hook(home, ["campaign-joined", "--id", vyro_key])
    assert r2_rep["ok"] is True
    assert r2_rep.get("already_joined") is True

    conn = db.connect(config.load(home))
    try:
        statuses = dict(conn.execute("SELECT id, status FROM campaigns").fetchall())
        assert statuses["clipster-101"] == "joined"
        assert statuses["vyro-202"] == "joined"
    finally:
        conn.close()


def test_ah3_campaign_joined_refusals_unsupported_unknown_paused_closed_locked_empty(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-open", source="contentrewards", status="open")
        kit.seed_campaign(conn, cid="clip-gated", source="clipster", status="gated")
        kit.seed_campaign(conn, cid="vyro-done", source="vyro", status="done")
        kit.seed_campaign(conn, cid="clip-pause", source="clipster", status="open")
    finally:
        conn.close()

    # Missing arg -> bad_args.
    r_bad = kit.run_hook(home, ["campaign-joined"])
    assert r_bad["ok"] is False
    assert r_bad["code"] == "bad_args"

    # Unknown campaign -> no_such_campaign.
    r_unk = kit.run_hook(home, ["campaign-joined", "--id", "does-not-exist"])
    assert r_unk["ok"] is False
    assert r_unk["code"] == "no_such_campaign"

    # Unsupported source (contentrewards) -> unsupported_source.
    r_unsup = kit.run_hook(home, ["campaign-joined", "--id", "cr-open"])
    assert r_unsup["ok"] is False
    assert r_unsup["code"] == "unsupported_source"

    # Gated and done campaigns -> cannot_join.
    for cid in ("clip-gated", "vyro-done"):
        r_closed = kit.run_hook(home, ["campaign-joined", "--id", cid])
        assert r_closed["ok"] is False
        assert r_closed["code"] == "cannot_join"

    # Paused bot -> cannot_join.
    kit.run_hook(home, ["bot-pause", "--reason", "owner break"])
    r_paused = kit.run_hook(home, ["campaign-joined", "--id", "clip-pause"])
    assert r_paused["ok"] is False
    assert r_paused["code"] == "cannot_join"
    kit.run_hook(home, ["bot-resume"])

    # Busy SQLite -> db_locked.
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["campaign-joined", "--id", "clip-pause"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"

    # Works while loop.lock is held.
    with abkit.hold_loop_lock(home / "loop.lock"):
        r_ok = kit.run_hook(home, ["campaign-joined", "--id", "clip-pause"])
        assert r_ok["ok"] is True

    # Empty new home -> no_such_campaign.
    empty_home = tmp_path / "empty-home"
    r_empty = kit.run_hook(empty_home, ["campaign-joined", "--id", "clipster-999"])
    assert r_empty["ok"] is False
    assert r_empty["code"] == "no_such_campaign"
