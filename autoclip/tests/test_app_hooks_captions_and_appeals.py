"""CLI tests for App Hooks AH4 (caption-get/set), AH10 (appeal-draft-set), and AH14 (appeals-settings-set).

Written strictly from docs/INVARIANTS.md (AH4, AH10, AH14, EC1 to EC4), ux-contract.md, and CONTRACT-NOTES.md.
"""
from __future__ import annotations

import yaml
from pathlib import Path

import abkit
import apphookkit as kit
from autoclip import appeal as appeal_mod
from autoclip import config, db


# ---------------------------------------------------------------------------
# AH4: caption-get and caption-set
# ---------------------------------------------------------------------------


def test_ah4_caption_get_readonly_fields_and_empty_home(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-cap", source="contentrewards", status="joined", platforms=["instagram", "youtube"])
        kit.seed_clip(
            conn,
            home,
            clip_id="clip-cap-1",
            campaign_id="cr-cap",
            platform="instagram",
            title="Founders story",
            caption_text="He left his job to build this",
        )
    finally:
        conn.close()

    before = kit.snapshot_tree(home)
    res = kit.run_hook(home, ["caption-get", "--id", "clip-cap-1"])
    after = kit.snapshot_tree(home)
    kit.assert_tree_unchanged(before, after, "caption-get read-only")

    assert res["ok"] is True
    assert res["clip_id"] == "clip-cap-1"
    assert res["platform"] == "instagram"
    assert res["exact"] is False
    assert res["title_limit"] == 69
    assert isinstance(res["caption_limit"], int) and res["caption_limit"] > 0
    assert isinstance(res["caption_limits"], dict)
    assert {"youtube", "instagram", "tiktok"}.issubset(res["caption_limits"].keys())
    assert "ad_label" in res
    assert isinstance(res["problems"], list)

    # Empty new home returns no_such_clip and creates nothing.
    empty_home = tmp_path / "empty-cap-home"
    r_empty = kit.run_hook(empty_home, ["caption-get", "--id", "clip-cap-1"])
    assert r_empty["ok"] is False
    assert r_empty["code"] == "no_such_clip"
    assert not empty_home.exists()

    # Works while loop.lock is held; returns db_locked when SQLite write lock is held.
    with abkit.hold_loop_lock(home / "loop.lock"):
        r_loop = kit.run_hook(home, ["caption-get", "--id", "clip-cap-1"])
        assert r_loop["ok"] is True

    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["caption-get", "--id", "clip-cap-1"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"


def test_ah4_caption_set_unicode_multiline_quotes_clear_and_idempotence(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-cap2", source="contentrewards", status="joined", platforms=["instagram", "youtube"])
        kit.seed_clip(conn, home, clip_id="clip-cap-2", campaign_id="cr-cap2", platform="instagram")
    finally:
        conn.close()

    title = 'Café "quoted" & \'single\''
    caption = 'First line café\nSecond line: "don\'t quit"\n#Ad'

    r_set = kit.run_hook(home, ["caption-set", "--id", "clip-cap-2", "--title", title, "--caption", caption])
    assert r_set["ok"] is True
    assert r_set["exact"] is True
    assert r_set["title"] == title
    assert r_set["caption"] == caption

    # Repeat identical call succeeds idempotently.
    r_rep = kit.run_hook(home, ["caption-set", "--id", "clip-cap-2", "--title", title, "--caption", caption])
    assert r_rep["ok"] is True
    assert r_rep["exact"] is True
    assert r_rep["caption"] == caption

    # caption-get returns stored exact pair.
    r_get = kit.run_hook(home, ["caption-get", "--id", "clip-cap-2"])
    assert r_get["ok"] is True
    assert r_get["exact"] is True
    assert r_get["title"] == title
    assert r_get["caption"] == caption

    # Clear removes exact caption; repeat --clear is idempotent.
    r_clr = kit.run_hook(home, ["caption-set", "--id", "clip-cap-2", "--clear"])
    assert r_clr["ok"] is True
    assert r_clr["exact"] is False

    r_clr2 = kit.run_hook(home, ["caption-set", "--id", "clip-cap-2", "--clear"])
    assert r_clr2["ok"] is True
    assert r_clr2["exact"] is False


def test_ah4_caption_set_validation_refusals_boundaries_and_posted_clip(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-cap3", source="contentrewards", status="joined", platforms=["instagram", "youtube"], required_tags=["#Ad"])
        kit.seed_clip(conn, home, clip_id="clip-ready", campaign_id="cr-cap3", platform="instagram", status="ready")
        kit.seed_clip(conn, home, clip_id="clip-posted", campaign_id="cr-cap3", platform="instagram", status="posted")
        kit.seed_post(conn, clip_id="clip-posted", account_id="ig1", platform="instagram", status="published")
        kit.seed_clip(conn, home, clip_id="clip-posting", campaign_id="cr-cap3", platform="instagram", status="posting")
    finally:
        conn.close()

    # Exact 69-char title succeeds; 70-char title fails with invalid_caption.
    ok_title = "A" * 69
    r_69 = kit.run_hook(home, ["caption-set", "--id", "clip-ready", "--title", ok_title, "--caption", "Valid body\n#Ad"])
    assert r_69["ok"] is True

    before_invalid = kit.run_hook(home, ["caption-get", "--id", "clip-ready"])

    # Bad args: missing id, missing caption, missing title, combining --clear with --title/--caption.
    for bad_args in (
        ["caption-set"],
        ["caption-set", "--id", "clip-ready"],
        ["caption-set", "--id", "clip-ready", "--title", "Only title"],
        ["caption-set", "--id", "clip-ready", "--caption", "Only caption #Ad"],
        ["caption-set", "--id", "clip-ready", "--clear", "--title", "Conflict"],
        ["caption-set", "--id", "clip-ready", "--clear", "--caption", "Conflict #Ad"],
        ["caption-get"],
    ):
        r_bad = kit.run_hook(home, bad_args)
        assert r_bad["ok"] is False
        assert r_bad["code"] == "bad_args", f"{bad_args} -> {r_bad}"

    # Unknown clip id -> no_such_clip.
    r_unk = kit.run_hook(home, ["caption-set", "--id", "no-such-clip", "--title", "Hi", "--caption", "Body #Ad"])
    assert r_unk["ok"] is False
    assert r_unk["code"] == "no_such_clip"

    # Invalid captions: 70-char title, 2201-char caption, empty caption, control char, missing disclosure on paid clip.
    invalid_cases = [
        ("A" * 70, "Body\n#Ad"),
        ("Good title", ("B" * 2198) + "\n#Ad"),
        ("Good title", ""),
        ("", "Body\n#Ad"),
        ("Good title", "Control\x07char\n#Ad"),
        ("Good title", "No disclosure tag on paid clip"),
        ("Good title", "Banned tag #fyp\n#Ad"),
    ]
    for bad_title, bad_cap in invalid_cases:
        r_inv = kit.run_hook(home, ["caption-set", "--id", "clip-ready", "--title", bad_title, "--caption", bad_cap])
        assert r_inv["ok"] is False
        assert r_inv["code"] == "invalid_caption", f"({bad_title!r}, len={len(bad_cap)}) -> {r_inv}"

    # Nothing changed on clip-ready after all invalid attempts.
    after_invalid = kit.run_hook(home, ["caption-get", "--id", "clip-ready"])
    assert after_invalid == before_invalid

    # Posted and posting clips refuse with invalid_caption.
    for locked_cid in ("clip-posted", "clip-posting"):
        r_p = kit.run_hook(home, ["caption-set", "--id", locked_cid, "--title", "New", "--caption", "Edited\n#Ad"])
        assert r_p["ok"] is False
        assert r_p["code"] == "invalid_caption", f"{locked_cid} -> {r_p}"

    # Busy SQLite -> db_locked.
    with kit.hold_db_write_lock(home / "state.db"):
        r_lock = kit.run_hook(home, ["caption-set", "--id", "clip-ready", "--title", "New", "--caption", "Edited\n#Ad"])
        assert r_lock["ok"] is False
        assert r_lock["code"] == "db_locked"




def test_ah4_caption_set_accepts_typed_emoji_without_cleanup_refusal(tmp_path: Path):
    """AH4 / EC2 ruling: bot clean-up is no reason to refuse a typed caption;
    typed emoji text is accepted and stored character for character."""
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_campaign(conn, cid="cr-emoji", source="contentrewards", status="joined", platforms=["instagram"])
        kit.seed_clip(conn, home, clip_id="clip-emoji", campaign_id="cr-emoji", platform="instagram")
    finally:
        conn.close()

    r = kit.run_hook(
        home,
        ["caption-set", "--id", "clip-emoji", "--title", "Emoji title", "--caption", "Line with emoji 🔥\n#Ad"],
    )
    assert r["ok"] is True, r
    assert r["caption"] == "Line with emoji 🔥\n#Ad"
    got = kit.run_hook(home, ["caption-get", "--id", "clip-emoji"])
    assert got["caption"] == "Line with emoji 🔥\n#Ad"


# ---------------------------------------------------------------------------
# AH10: appeal-draft-set
# ---------------------------------------------------------------------------


def test_ah10_appeal_draft_set_500_vs_501_unicode_and_idempotence(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        kit.seed_appeal(conn, submission_id="sub-edit-1", state="pending_evidence", draft="Old draft")
    finally:
        conn.close()

    # Exactly 500 characters (with emoji, quotes, accents, line breaks) succeeds.
    prefix = 'Café "organic" \'views\'\nLine 2 🔥 '
    draft_500 = prefix + ("x" * (500 - len(prefix)))
    assert len(draft_500) == 500

    r_ok = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", draft_500])
    assert r_ok["ok"] is True, f"500-char draft unexpectedly refused: {r_ok!r}"

    # Repeat call overwrites idempotently.
    draft_2 = 'Updated draft with "quotes" and line\nbreak ✅'
    r_rep = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", draft_2])
    assert r_rep["ok"] is True

    conn = db.connect(config.load(home))
    try:
        stored = conn.execute("SELECT draft FROM appeals WHERE submission_id='sub-edit-1'").fetchone()[0]
        assert stored == draft_2
    finally:
        conn.close()

    # 501 characters refused with draft_too_long BEFORE opening database (even while DB is locked!).
    draft_501 = "y" * 501
    with kit.hold_db_write_lock(home / "state.db"):
        r_501 = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", draft_501])
        assert r_501["ok"] is False
        assert r_501["code"] == "draft_too_long"

        # Empty or control characters rejected with invalid_draft BEFORE opening database!
        r_empty = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", "   "])
        assert r_empty["ok"] is False
        assert r_empty["code"] == "invalid_draft"

        r_ctrl = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", "bad\x07text"])
        assert r_ctrl["ok"] is False
        assert r_ctrl["code"] == "invalid_draft"

        # Valid draft while DB is locked returns db_locked.
        r_locked = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-edit-1", "--text", "Valid text"])
        assert r_locked["ok"] is False
        assert r_locked["code"] == "db_locked"

    # Stored draft is still draft_2.
    conn = db.connect(config.load(home))
    try:
        stored = conn.execute("SELECT draft FROM appeals WHERE submission_id='sub-edit-1'").fetchone()[0]
        assert stored == draft_2
    finally:
        conn.close()


def test_ah10_appeal_draft_set_refuses_sent_or_attempted_unknown_empty_and_bad_args(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    try:
        for i, st in enumerate(sorted(appeal_mod.ATTEMPTED_OR_FINAL_STATES)):
            kit.seed_appeal(conn, submission_id=f"sub-final-{i}", state=st, draft=f"locked-{st}")
        kit.seed_appeal(
            conn,
            submission_id="sub-attempted-ts",
            state="pending_evidence",
            draft="locked-attempted",
            send_attempted_at=kit.now_utc().isoformat(),
        )
        kit.seed_appeal(
            conn,
            submission_id="sub-sent-ts",
            state="pending_evidence",
            draft="locked-sent",
            sent_at=kit.now_utc().isoformat(),
        )
    finally:
        conn.close()

    # Every attempted/final state and timestamp-marked appeal refuses with appeal_already_sent.
    for i, st in enumerate(sorted(appeal_mod.ATTEMPTED_OR_FINAL_STATES)):
        sid = f"sub-final-{i}"
        r = kit.run_hook(home, ["appeal-draft-set", "--id", sid, "--text", "Should not overwrite"])
        assert r["ok"] is False
        assert r["code"] == "appeal_already_sent", f"state={st} -> {r}"

    for sid in ("sub-attempted-ts", "sub-sent-ts"):
        r = kit.run_hook(home, ["appeal-draft-set", "--id", sid, "--text", "Should not overwrite"])
        assert r["ok"] is False
        assert r["code"] == "appeal_already_sent", f"{sid} -> {r}"

    # Verify none of those drafts changed.
    conn = db.connect(config.load(home))
    try:
        assert conn.execute("SELECT draft FROM appeals WHERE submission_id='sub-attempted-ts'").fetchone()[0] == "locked-attempted"
        assert conn.execute("SELECT draft FROM appeals WHERE submission_id='sub-sent-ts'").fetchone()[0] == "locked-sent"
    finally:
        conn.close()

    # Unknown submission -> no_such_appeal.
    r_unk = kit.run_hook(home, ["appeal-draft-set", "--id", "sub-missing", "--text", "Hello"])
    assert r_unk["ok"] is False
    assert r_unk["code"] == "no_such_appeal"

    # Bad args -> bad_args.
    for bad_args in (["appeal-draft-set"], ["appeal-draft-set", "--id", "sub-missing"]):
        r_bad = kit.run_hook(home, bad_args)
        assert r_bad["ok"] is False
        assert r_bad["code"] == "bad_args"

    # Empty new home -> no_such_appeal.
    empty_home = tmp_path / "empty-appeal-home"
    r_emp = kit.run_hook(empty_home, ["appeal-draft-set", "--id", "sub-1", "--text", "Valid text"])
    assert r_emp["ok"] is False
    assert r_emp["code"] == "no_such_appeal"


# ---------------------------------------------------------------------------
# AH14: appeals-settings-set
# ---------------------------------------------------------------------------


def test_ah14_appeals_settings_set_preserves_yaml_comments(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    r = kit.run_hook(home, ["appeals-settings-set", "--mode", "off", "--about", 'About "off" café 🎬'])
    assert r["ok"] is True
    raw_yaml = (home / "accounts.yaml").read_text(encoding="utf-8")
    assert kit.YAML_COMMENT_HEADER.strip() in raw_yaml
    assert kit.YAML_COMMENT_INLINE.strip() in raw_yaml


def test_ah14_appeals_settings_set_modes_off_auto_ask_unrelated_keys_and_validation(tmp_path: Path):
    home = tmp_path / "home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    # Accept auto, ask, and off; preserve unrelated YAML keys.
    for mode in ("off", "auto", "ask", "off"):
        about = f'About "{mode}" café 🎬'
        r = kit.run_hook(home, ["appeals-settings-set", "--mode", mode, "--about", about])
        assert r["ok"] is True
        raw_yaml = (home / "accounts.yaml").read_text(encoding="utf-8")
        assert f"{kit.UNRELATED_KEY_NAME}: {kit.UNRELATED_KEY_VALUE}" in raw_yaml
        parsed = yaml.safe_load(raw_yaml)
        assert parsed["settings"]["appeals"]["mode"] == mode

    # Repeat call is idempotent.
    r_rep = kit.run_hook(home, ["appeals-settings-set", "--mode", "off"])
    assert r_rep["ok"] is True

    # Invalid mode -> invalid_mode, empty call -> bad_args; YAML untouched.
    yaml_before = (home / "accounts.yaml").read_bytes()
    r_inv = kit.run_hook(home, ["appeals-settings-set", "--mode", "never"])
    assert r_inv["ok"] is False
    assert r_inv["code"] == "invalid_mode"

    r_empty = kit.run_hook(home, ["appeals-settings-set"])
    assert r_empty["ok"] is False
    assert r_empty["code"] == "bad_args"
    assert (home / "accounts.yaml").read_bytes() == yaml_before

    # Works while loop.lock AND SQLite lock are held (does not require state.db).
    with abkit.hold_loop_lock(home / "loop.lock"), kit.hold_db_write_lock(home / "state.db"):
        r_live = kit.run_hook(home, ["appeals-settings-set", "--mode", "auto"])
        assert r_live["ok"] is True

    # Empty new home works without state.db.
    empty_home = tmp_path / "fresh-appeals-home"
    r_fresh = kit.run_hook(empty_home, ["appeals-settings-set", "--mode", "off"])
    assert r_fresh["ok"] is True
    assert not (empty_home / "state.db").exists()
