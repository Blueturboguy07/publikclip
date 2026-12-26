"""Clear a stop from the remote desk: action `resume_account` (spec-blocks.md, Part 3).

Written from the spec and the public contract only (autoclip.remote.ALLOWED_ACTIONS, remote.validate, remote.tick,
the `autoclip remote send` CLI, account_events rows, autoclip.loop.scan_clips and loop.run). Nothing here reads the
implementation.

What the spec fixes, and how each part is checked:
  3.1 NEW action `resume_account` in remote.ALLOWED_ACTIONS, one argument: an account key (a configured account id or
      `marketplace:contentrewards`). It does what `autoclip resume-account` does: records a `resumed` event for that
      key, with a detail that says it came from a remote command.
  3.2 Result (an entry of status["commands"] with "ok" and "text"): ok when the key had a stop still in the future and
      it was ended; ok with the message "not stopped" and NO event when it had none; not ok and nothing recorded for an
      unknown key or a malformed argument. The argument pattern: letters, digits, underscore, hyphen, colon, 1 to 64
      characters.
  3.3 Every existing rule for remote commands: allowlist only, each command id runs at most once ever, the
      `remote send` CLI accepts the new action with its one argument.
  3.4 After it ran: status `blocks` no longer lists the key, Part 2 no longer holds its campaigns' clips, and joins and
      submissions are no longer refused by the stop.

These tests run the REAL command runner (tick is called without a runner), the real database and the fixed midday clock
the suite installs, so the `resumed` event the command writes is stamped at the tick's `now`. The fleet is the shared
`world` one: ig1 and yt1 on podcasts, ig_g on gaming, ig_off switched off.

Assumptions where the spec is open are marked ASSUMPTION in the test that makes them.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import at, make_campaign
from loopclock import FakeClock
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,  # noqa: F401
                     seed_ready_clip, utcnow)  # utcnow and run_loop_once also install the fixed midday clock
from test_pacing import assert_allowed_now, assert_blocked_until, slot
from test_remote import NOW, Desk, cmd
from test_remote_visibility import world  # noqa: F401  (world is a pytest fixture)
from test_resume_account_cli import run_cli
from test_skipped_clip_reasons import acct, camp, loop  # noqa: F401  (loop is a pytest fixture)

MKT = "marketplace:contentrewards"
ACTION = "resume_account"
HOURS = 48
FAR = "2027-06-30T00:00:00+00:00"
GOOD_KEYS = ["ig1", "yt1", "ig_off", MKT, "a", "A9", "a-b_c:D9", "x" * 64, "-lead", "9"]


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def tick_real(desk, *commands, now=NOW) -> dict:
    """One tick with the REAL command runner (no `runner` is injected); git, loop and publish stay fakes."""
    from autoclip import remote

    desk.send(*commands)
    return remote.tick(desk.env.conn, desk.env.cfg, now=now, git=desk.git, loop_alive=desk.alive,
                       start_loop=desk.starter, publish=desk.publish)


def result_of(st: dict, command_id: str) -> dict:
    found = [c for c in st["commands"] if c["id"] == command_id]
    assert len(found) == 1, f"no single result for {command_id}: {st['commands']}"
    return found[0]


def events_table(env) -> list[tuple]:
    return env.rows("SELECT * FROM account_events ORDER BY rowid")


def resumed_rows(env, key: str | None = None) -> list[tuple]:
    if key is None:
        return env.rows("SELECT account_id, ts, detail FROM account_events WHERE kind='resumed' ORDER BY rowid")
    return env.rows("SELECT account_id, ts, detail FROM account_events WHERE kind='resumed' AND account_id=? "
                    "ORDER BY rowid", (key,))


def stop(env, key: str, ago: timedelta = timedelta(hours=2), kind: str = "challenge", detail: str = "checkpoint"):
    env.seed.event(key, NOW - ago, kind, detail)


def listed(st: dict) -> list[str]:
    assert "blocks" in st, f"status has no 'blocks' key: {sorted(st)}"
    return [e["account"] for e in st["blocks"]]


def one(key: str, command_id: str = "r1") -> dict:
    return cmd(command_id, ACTION, key)


def action_exists() -> None:
    """Control for every refusal test: the action itself is known, so a refusal is about the argument, not the name."""
    from autoclip import remote

    assert ACTION in remote.ALLOWED_ACTIONS, "the action is not on the allowlist yet"
    assert remote.validate(one("ig1")) is None, "a plain configured account id is accepted"


# ================================================================================================================
# 3.1 and 3.3: the allowlist and validate
# ================================================================================================================
def test_resume_account_is_on_the_allowlist():
    from autoclip import remote

    assert ACTION in remote.ALLOWED_ACTIONS


def test_the_allowlist_is_the_old_seven_plus_resume_account_and_nothing_else():
    from autoclip import remote

    old = {"restart_loop", "start_loop", "unmute", "reclip", "clean", "start_overlay", "status"}
    assert set(remote.ALLOWED_ACTIONS) == old | {ACTION}


@pytest.mark.parametrize("key", GOOD_KEYS)
def test_validate_accepts_a_key_made_of_letters_digits_underscore_hyphen_and_colon(key):
    from autoclip import remote

    assert remote.validate(one(key)) is None, key


def test_validate_accepts_64_characters_and_refuses_65():
    from autoclip import remote

    assert remote.validate(one("k" * 64)) is None
    err = remote.validate(one("k" * 65))
    assert isinstance(err, str) and err.strip()


@pytest.mark.parametrize("key", [
    "", " ", "ig 1", "ig1 ", " ig1", "ig1\n", "ig1\nrm -rf /", "\nig1", "ig1\r", "ig1\t", "ig1;ls", "ig1 && calc",
    "ig1|more", "$(whoami)", "`whoami`", "../ig1", "ig1/", "ig.1", "ig1\x00", "ig1,yt1", "ig1*", "ig1'", 'ig1"',
    "ig1#", "ig1@", "ig1%", "ig1=", "ig1+", "ig1!", "ig1?", "ig1~", "ig1\\", "{ig1}", "(ig1)", "[ig1]", "ig1<", "ig1>",
])
def test_validate_refuses_a_key_with_any_other_character(key):
    action_exists()
    from autoclip import remote

    err = remote.validate(one(key))
    assert isinstance(err, str) and err.strip(), f"key {key!r} was accepted"


@pytest.mark.parametrize("args", [[], ["ig1", "yt1"], ["ig1", "ig1"], [5], [None], [["ig1"]], [{"k": "ig1"}],
                                  [True], "ig1", None, {"key": "ig1"}, 7])
def test_validate_refuses_the_wrong_argument_shape(args):
    action_exists()
    from autoclip import remote

    err = remote.validate({"id": "r1", "action": ACTION, "args": args})
    assert isinstance(err, str) and err.strip(), f"args {args!r} were accepted"


def test_validate_still_refuses_an_action_that_is_not_on_the_list():
    action_exists()
    from autoclip import remote

    for action in ("resume", "resume-account", "RESUME_ACCOUNT", "resume_account ", "resume_accounts"):
        err = remote.validate({"id": "x1", "action": action, "args": ["ig1"]})
        assert isinstance(err, str) and err.strip(), action


def test_the_other_actions_still_take_the_arguments_they_took():
    from autoclip import remote

    assert remote.validate(cmd("a", "clean")) is None
    assert remote.validate(cmd("b", "unmute", "abcdef123456")) is None
    assert isinstance(remote.validate(cmd("c", "clean", "ig1")), str), "clean still takes no argument"


# ================================================================================================================
# 3.1 and 3.2: a stop is ended
# ================================================================================================================
def test_a_stopped_account_is_resumed_and_the_result_is_ok(world):
    stop(world.env, "ig1", timedelta(hours=2), "challenge", "checkpoint page")
    before = events_table(world.env)
    st = tick_real(world.desk, one("ig1"))
    res = result_of(st, "r1")
    assert res["ok"] is True, res
    assert res["action"] == ACTION and res["args"] == ["ig1"]
    rows = resumed_rows(world.env)
    assert [r[0] for r in rows] == ["ig1"], "exactly one resumed event, for that key"
    assert len(events_table(world.env)) == len(before) + 1, "and nothing else was written to the events"
    assert events_table(world.env)[: len(before)] == before, "the earlier events are untouched"


def test_the_resumed_event_says_it_came_from_a_remote_command(world):
    stop(world.env, "ig1")
    tick_real(world.desk, one("ig1"))
    (_key, _ts, detail), = resumed_rows(world.env, "ig1")
    assert "remote" in detail.lower(), detail


def test_the_resumed_event_is_stamped_at_the_ticks_time_after_the_block(world):
    stop(world.env, "ig1", timedelta(hours=2))
    tick_real(world.desk, one("ig1"))
    (_key, ts, _detail), = resumed_rows(world.env, "ig1")
    from datetime import datetime

    stamped = datetime.fromisoformat(ts)
    assert stamped >= NOW - timedelta(hours=2), "the resumed event is newer than the block it ends"
    assert abs(stamped - NOW) <= timedelta(seconds=1), "stamped with the clock of the tick"


def test_a_stopped_marketplace_key_is_resumed_and_the_result_is_ok(world):
    stop(world.env, MKT, timedelta(hours=2), "login_required", "sign in links")
    st = tick_real(world.desk, one(MKT))
    assert result_of(st, "r1")["ok"] is True
    assert [r[0] for r in resumed_rows(world.env)] == [MKT]


def test_a_stopped_account_that_is_switched_off_can_be_resumed_too(world):
    stop(world.env, "ig_off", timedelta(hours=2), "action_block", "slow down")
    st = tick_real(world.desk, one("ig_off"))
    assert result_of(st, "r1")["ok"] is True
    assert [r[0] for r in resumed_rows(world.env)] == ["ig_off"]


@pytest.mark.parametrize("kind", ["challenge", "captcha", "login_required", "action_block"])
def test_every_blocking_kind_can_be_ended(world, kind):
    stop(world.env, MKT, timedelta(hours=1), kind, "x")
    st = tick_real(world.desk, one(MKT))
    assert result_of(st, "r1")["ok"] is True and len(resumed_rows(world.env, MKT)) == 1


def test_the_result_is_in_the_status_of_the_tick_that_ran_it_and_in_the_done_file(world):
    stop(world.env, "yt1")
    st = tick_real(world.desk, one("yt1", "rid-77"))
    assert result_of(st, "rid-77")["ok"] is True
    done = json.loads(world.desk.done_file.read_text(encoding="utf-8"))
    assert "rid-77" in done and done["rid-77"]["action"] == ACTION and done["rid-77"]["ok"] is True
    later = tick_real(world.desk, one("yt1", "rid-77"), now=NOW + timedelta(minutes=5))
    assert all(c["id"] != "rid-77" for c in later["commands"]), "results of commands run this tick only"


# ----------------------------------------------------------------------------------------------------------------
# which stops count as "still in the future"
# ----------------------------------------------------------------------------------------------------------------
def test_not_stopped_when_there_is_no_event_at_all_ok_with_the_message_and_no_event(world):
    before = events_table(world.env)
    st = tick_real(world.desk, one("ig1"))
    res = result_of(st, "r1")
    assert res["ok"] is True
    assert "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before, "no event was recorded"
    assert resumed_rows(world.env) == []


def test_not_stopped_for_the_marketplace_key_with_no_event_too(world):
    st = tick_real(world.desk, one(MKT))
    res = result_of(st, "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower()
    assert resumed_rows(world.env) == []


def test_a_stop_one_second_before_its_end_is_still_ended(world):
    stop(world.env, "ig1", timedelta(hours=HOURS) - timedelta(seconds=1))
    st = tick_real(world.desk, one("ig1"))
    res = result_of(st, "r1")
    assert res["ok"] is True and "not stopped" not in res["text"].lower(), res
    assert len(resumed_rows(world.env, "ig1")) == 1


def test_a_stop_that_ends_exactly_now_is_not_stopped_and_writes_no_event(world):
    # ASSUMPTION: "still in the future" is strict, so a stop that ends at this very second is already over
    stop(world.env, "ig1", timedelta(hours=HOURS))
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before


def test_a_stop_one_second_after_its_end_is_not_stopped_and_writes_no_event(world):
    stop(world.env, "ig1", timedelta(hours=HOURS, seconds=1))
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before


def test_a_stop_that_ran_out_long_ago_is_not_stopped(world):
    stop(world.env, MKT, timedelta(days=9))
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one(MKT)), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower()
    assert events_table(world.env) == before


def test_a_stop_that_was_already_ended_by_a_resumed_event_is_not_stopped(world):
    stop(world.env, "ig1", timedelta(hours=10))
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "resumed", "owner did it by hand")
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before, "no second resumed event"


def test_a_resumed_event_older_than_the_block_does_not_count_the_block_is_still_stopped(world):
    world.env.seed.event("ig1", NOW - timedelta(hours=11), "resumed", "before the block")
    stop(world.env, "ig1", timedelta(hours=10))
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" not in res["text"].lower()
    assert len(resumed_rows(world.env, "ig1")) == 2


def test_events_that_are_not_blocks_are_not_a_stop(world):
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "note", "just a note")
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "niche_change", "podcasts")
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower()
    assert events_table(world.env) == before


def test_the_stop_of_another_key_is_not_this_keys_stop(world):
    stop(world.env, "yt1")
    stop(world.env, MKT)
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower()
    assert events_table(world.env) == before


# ----------------------------------------------------------------------------------------------------------------
# refused: unknown key, malformed argument
# ----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("key", ["ghost", "IG1", "Ig1", "ig", "ig12", "marketplace:whop", "marketplace:", "marketplace",
                                 "marketplace:contentrewards:x", "MARKETPLACE:CONTENTREWARDS", "ig1:x", "-ig1", "0"])
def test_an_unknown_key_is_refused_and_nothing_is_recorded(world, key):
    action_exists()
    stop(world.env, "ig1")
    stop(world.env, MKT)
    before = events_table(world.env)
    st = tick_real(world.desk, one(key))
    res = result_of(st, "r1")
    assert res["ok"] is False, res
    assert events_table(world.env) == before, "nothing was recorded"


def test_an_unknown_key_with_a_stop_row_of_its_own_is_still_refused(world):
    action_exists()
    """A stop written for a key that is not configured cannot be ended from the remote desk."""
    world.env.seed.event("ghost", NOW - timedelta(hours=1), "challenge", "x")
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ghost")), "r1")
    assert res["ok"] is False
    assert events_table(world.env) == before


@pytest.mark.parametrize("args", [[], ["ig1", "yt1"], [5], [None], "ig1", ["ig1\n"], ["ig1 "], [" ig1"], ["ig1;ls"],
                                  ["../ig1"], ["ig1 && calc"], [""], ["k" * 65], ["ig.1"], [["ig1"]]])
def test_a_malformed_argument_is_refused_and_nothing_is_recorded(world, args):
    action_exists()
    stop(world.env, "ig1")
    before = events_table(world.env)
    st = tick_real(world.desk, {"id": "bad-1", "action": ACTION, "args": args})
    res = result_of(st, "bad-1")
    assert res["ok"] is False, res
    assert events_table(world.env) == before, "nothing was recorded"
    assert resumed_rows(world.env) == []


def test_a_refused_command_is_not_run_on_a_later_tick_either(world):
    action_exists()
    stop(world.env, "ig1")
    bad = {"id": "bad-2", "action": ACTION, "args": ["ig1; whoami"]}
    tick_real(world.desk, bad)
    tick_real(world.desk, bad, now=NOW + timedelta(minutes=5))
    tick_real(world.desk, bad, now=NOW + timedelta(minutes=10))
    assert resumed_rows(world.env) == []


def test_a_refused_command_does_not_stop_a_good_one_in_the_same_file(world):
    stop(world.env, "ig1")
    st = tick_real(world.desk, {"id": "bad-3", "action": ACTION, "args": ["ig1 ;"]}, one("ig1", "good-3"))
    assert result_of(st, "bad-3")["ok"] is False and result_of(st, "good-3")["ok"] is True
    assert len(resumed_rows(world.env, "ig1")) == 1


# ----------------------------------------------------------------------------------------------------------------
# only the named key is ended
# ----------------------------------------------------------------------------------------------------------------
def test_resuming_one_key_leaves_every_other_stop_in_force(world):
    for key in ("ig1", "yt1", "ig_off", MKT):
        stop(world.env, key)
    tick_real(world.desk, one("yt1"))
    st = tick_real(world.desk, now=NOW + timedelta(minutes=5))
    assert listed(st) == [MKT, "ig1", "ig_off"], "yt1 is gone, the rest stay"
    assert [r[0] for r in resumed_rows(world.env)] == ["yt1"]


def test_resuming_the_marketplace_does_not_end_an_account_stop_and_the_other_way_round(world):
    stop(world.env, MKT)
    stop(world.env, "ig1")
    tick_real(world.desk, one(MKT, "m1"))
    assert listed(tick_real(world.desk, one(MKT, "m1"), now=NOW + timedelta(minutes=5))) == ["ig1"]
    tick_real(world.desk, one(MKT, "m1"), one("ig1", "a1"), now=NOW + timedelta(minutes=10))
    assert listed(tick_real(world.desk, one(MKT, "m1"), one("ig1", "a1"), now=NOW + timedelta(minutes=15))) == []


# ================================================================================================================
# 3.3: the existing rules for remote commands
# ================================================================================================================
def test_each_command_id_runs_once_ever(world):
    stop(world.env, "ig1", timedelta(hours=3))
    tick_real(world.desk, one("ig1", "once-1"))
    assert len(resumed_rows(world.env, "ig1")) == 1
    # a new block, then the same command id again: it must not run
    world.env.seed.event("ig1", NOW + timedelta(minutes=3), "challenge", "blocked again")
    st = tick_real(world.desk, one("ig1", "once-1"), now=NOW + timedelta(minutes=10))
    assert len(resumed_rows(world.env, "ig1")) == 1, "the same id did not run a second time"
    assert listed(st) == ["ig1"], "so the new stop is still in force"
    assert all(c["id"] != "once-1" for c in st["commands"])


def test_a_new_id_clears_the_new_stop(world):
    stop(world.env, "ig1", timedelta(hours=3))
    tick_real(world.desk, one("ig1", "once-1"))
    world.env.seed.event("ig1", NOW + timedelta(minutes=3), "challenge", "blocked again")
    st = tick_real(world.desk, one("ig1", "once-1"), one("ig1", "again-2"), now=NOW + timedelta(minutes=10))
    assert result_of(st, "again-2")["ok"] is True
    assert len(resumed_rows(world.env, "ig1")) == 2
    assert listed(tick_real(world.desk, now=NOW + timedelta(minutes=20))) == []


def test_the_same_id_twice_in_one_file_runs_once(world):
    stop(world.env, "ig1")
    tick_real(world.desk, one("ig1", "dup"), one("ig1", "dup"))
    assert len(resumed_rows(world.env, "ig1")) == 1


def test_two_ids_for_the_same_stop_the_second_finds_it_already_ended(world):
    stop(world.env, "ig1")
    st = tick_real(world.desk, one("ig1", "first"), one("ig1", "second"))
    assert result_of(st, "first")["ok"] is True and "not stopped" not in result_of(st, "first")["text"].lower()
    second = result_of(st, "second")
    assert second["ok"] is True and "not stopped" in second["text"].lower(), second
    assert len(resumed_rows(world.env, "ig1")) == 1, "no second event"


def test_commands_run_in_file_order_a_resume_before_a_block_check(world):
    stop(world.env, "ig1")
    stop(world.env, "yt1")
    st = tick_real(world.desk, one("yt1", "c1"), one("ig1", "c2"), one("ghost", "c3"))
    assert [c["id"] for c in st["commands"]] == ["c1", "c2", "c3"]
    assert [r[0] for r in resumed_rows(world.env)] == ["yt1", "ig1"]


def test_the_done_ids_survive_a_fresh_process(world):
    import importlib

    from autoclip import db, remote

    stop(world.env, "ig1", timedelta(hours=3))
    tick_real(world.desk, one("ig1", "persist-1"))
    importlib.reload(remote)
    world.desk.patch_repos(world.desk.ops, world.desk.engine)
    world.env.conn.close()
    world.env.conn = db.connect(world.env.cfg)
    world.env.conn.execute("INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
                           ("ig1", (NOW + timedelta(minutes=3)).isoformat(), "challenge", "blocked again"))
    world.env.conn.commit()
    tick_real(world.desk, one("ig1", "persist-1"), now=NOW + timedelta(hours=1))
    assert len(resumed_rows(world.env, "ig1")) == 1


def test_pause_does_not_refuse_it_only_restart_and_start_loop_are_refused(world):
    stop(world.env, "ig1")
    world.env.touch_pause()
    st = tick_real(world.desk, one("ig1"))
    assert result_of(st, "r1")["ok"] is True
    assert len(resumed_rows(world.env, "ig1")) == 1


def test_it_is_a_command_of_the_command_file_not_a_side_door(world):
    action_exists()
    """Nothing is written without a command: a tick with no commands leaves the events alone."""
    stop(world.env, "ig1")
    before = events_table(world.env)
    tick_real(world.desk)
    tick_real(world.desk, now=NOW + timedelta(minutes=5))
    assert events_table(world.env) == before


# ----------------------------------------------------------------------------------------------------------------
# the CLI
# ----------------------------------------------------------------------------------------------------------------
def test_the_remote_send_cli_accepts_the_new_action_with_its_one_argument(world):
    code = run_cli("remote", "send", ACTION, "ig1")
    assert code in (0, None), f"remote send exited with {code!r}"
    written = json.loads(world.desk.commands_path.read_text(encoding="utf-8"))
    sent = [c for c in written["commands"] if c["action"] == ACTION]
    assert len(sent) == 1 and sent[0]["args"] == ["ig1"]
    assert isinstance(sent[0]["id"], str) and sent[0]["id"]


def test_the_remote_send_cli_accepts_the_marketplace_key(world):
    assert run_cli("remote", "send", ACTION, MKT) in (0, None)
    written = json.loads(world.desk.commands_path.read_text(encoding="utf-8"))
    assert [c["args"] for c in written["commands"] if c["action"] == ACTION] == [[MKT]]


def test_a_command_sent_by_the_cli_is_run_by_the_next_tick_and_ends_the_stop(world):
    stop(world.env, "ig1")
    assert run_cli("remote", "send", ACTION, "ig1") in (0, None)
    from autoclip import remote

    st = remote.tick(world.env.conn, world.env.cfg, now=NOW, git=world.desk.git, loop_alive=world.desk.alive,
                     start_loop=world.desk.starter, publish=world.desk.publish)
    ran = [c for c in st["commands"] if c["action"] == ACTION]
    assert len(ran) == 1 and ran[0]["ok"] is True and ran[0]["args"] == ["ig1"]
    assert len(resumed_rows(world.env, "ig1")) == 1


def test_the_cli_still_refuses_an_action_that_is_not_on_the_list(world):
    action_exists()
    code = run_cli("remote", "send", "resume_everything", "ig1")
    assert code not in (0, None)


# ================================================================================================================
# 3.4: the after-effects
# ================================================================================================================
def test_the_next_status_no_longer_lists_the_key(world):
    stop(world.env, MKT, timedelta(hours=2), "login_required", "sign in links")
    stop(world.env, "ig1", timedelta(hours=2))
    assert listed(world.tick()) == [MKT, "ig1"], "control: both are listed before the command"
    tick_real(world.desk, one(MKT))
    assert listed(tick_real(world.desk, one(MKT), now=NOW + timedelta(minutes=5))) == ["ig1"]
    tick_real(world.desk, one(MKT), one("ig1", "r2"), now=NOW + timedelta(minutes=10))
    assert listed(tick_real(world.desk, one(MKT), one("ig1", "r2"), now=NOW + timedelta(minutes=15))) == []


def test_the_stop_readers_see_the_stop_as_over_so_joins_and_submissions_are_not_refused(world):
    """ASSUMPTION: joins and submissions ask the stop through the account events, so what they see is the stop end
    that db.block_windows reads for the marketplace key."""
    from autoclip import db

    stop(world.env, MKT, timedelta(hours=2), "login_required", "sign in")
    end, _half = db.block_windows(world.env.conn, MKT, world.env.cfg.block_hours)
    assert end is not None and end > NOW, "control: the stop is in force before the command"
    tick_real(world.desk, one(MKT))
    end, _half = db.block_windows(world.env.conn, MKT, world.env.cfg.block_hours)
    assert end is None or end <= NOW + timedelta(seconds=1), f"the stop still runs to {end}"
    from autoclip.post import pacing

    stop_end, _ = pacing.block_state(world.env.conn, world.env.cfg, MKT)
    assert stop_end is None or stop_end.replace(tzinfo=NOW.tzinfo) <= NOW + timedelta(seconds=1)


def test_part_two_no_longer_holds_the_clips_of_the_campaign_after_the_command(world, loop):
    camp(world, "cr-a", ends_at=FAR)
    world.clip("cr-a", "a")
    stop(world.env, MKT, timedelta(hours=2), "login_required", "sign in")
    held = loop.scan_clips(world.env.conn, acct(world, "ig1"), NOW, None, {"instagram", "youtube"}, mark=False)
    assert held[0] == [] and held[1]["marketplace_stopped"] == 1, "control: held before the command"
    tick_real(world.desk, one(MKT))
    now = NOW + timedelta(minutes=1)
    cands, stats = loop.scan_clips(world.env.conn, acct(world, "ig1"), now, None, {"instagram", "youtube"}, mark=False)
    assert len(cands) == 1 and stats["ready"] == 1 and stats["marketplace_stopped"] == 0
    assert world.stage("ig1", now=now)["action"] == "would_post"


@pytest.fixture
def lenv(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return e


def test_a_real_post_pass_posts_the_clip_right_after_the_command(lenv, tmp_path, monkeypatch):
    pick_campaign(lenv, make_campaign(id="cr-1", ends_at=FAR, platforms=["instagram", "youtube"],
                                      cpm_by_platform={"instagram": 3.0, "youtube": 3.0}))
    path = tmp_path / "ready.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(lenv, campaign_id="cr-1", path=path, platform="instagram")
    desk = Desk(lenv, tmp_path, monkeypatch)
    now = utcnow()
    lenv.seed.event(MKT, now - timedelta(hours=2), "login_required", "sign in links")
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert spy.calls == [], "control: held while the marketplace is stopped"
    st = tick_real(desk, one(MKT), now=now)
    assert result_of(st, "r1")["ok"] is True
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)], "the next pass posts it, no restart needed"


def test_a_real_post_pass_stays_held_when_the_command_named_another_key(lenv, tmp_path, monkeypatch):
    pick_campaign(lenv, make_campaign(id="cr-1", ends_at=FAR, platforms=["instagram", "youtube"],
                                      cpm_by_platform={"instagram": 3.0, "youtube": 3.0}))
    path = tmp_path / "ready.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(lenv, campaign_id="cr-1", path=path, platform="instagram")
    desk = Desk(lenv, tmp_path, monkeypatch)
    now = utcnow()
    lenv.seed.event(MKT, now - timedelta(hours=2), "login_required", "sign in links")
    lenv.seed.event("yt1", now - timedelta(hours=2), "challenge", "account only")
    spy = install_post_spy(monkeypatch)
    st = tick_real(desk, one("yt1"), now=now)
    assert result_of(st, "r1")["ok"] is True, "setup: the other key's stop was ended"
    run_loop_once(lenv)
    assert spy.calls == [], "resuming the account does not free the marketplace clips"


def test_the_account_posts_at_half_volume_after_the_remote_resume_like_after_the_cli(make_env, tmp_path, monkeypatch):
    """3.1: it does what `autoclip resume-account` does, so the half volume stretch follows (first band: cap 2 -> 1)."""
    env = make_env()
    desk = Desk(env, tmp_path, monkeypatch)
    now = at(5, 12)
    FakeClock(now).install(monkeypatch)
    env.seed.event("yt1", at(5, 10), "challenge", "checkpoint page")
    env.seed.post("yt1", at(5, 1), platform="youtube")  # one post earlier today, before the challenge
    assert_blocked_until(slot(env, "yt1", now), at(7, 10))  # control: the challenge stop is in force
    st = tick_real(desk, one("yt1"), now=now)
    assert result_of(st, "r1")["ok"] is True
    assert_blocked_until(slot(env, "yt1", now), at(6, 0))  # full volume (cap 2) would allow a second post today


def test_the_account_is_free_to_post_right_after_the_remote_resume(make_env, tmp_path, monkeypatch):
    env = make_env()
    desk = Desk(env, tmp_path, monkeypatch)
    now = at(12, 12)
    FakeClock(now).install(monkeypatch)
    env.seed.event("ig1", at(12, 10), "challenge", "checkpoint page")
    assert_blocked_until(slot(env, "ig1", now), at(14, 10))
    tick_real(desk, one("ig1"), now=now)
    assert_allowed_now(slot(env, "ig1", now), now)


def test_resuming_through_the_remote_desk_and_through_the_cli_leave_the_same_kind_of_event(make_env, tmp_path,
                                                                                         monkeypatch):
    env = make_env()
    desk = Desk(env, tmp_path, monkeypatch)
    now = at(12, 12)
    FakeClock(now).install(monkeypatch)
    env.seed.event("ig1", at(12, 10), "challenge", "checkpoint page")
    env.seed.event("ig2", at(12, 10), "challenge", "checkpoint page")
    run_cli("resume-account", "ig1")
    tick_real(desk, one("ig2"), now=now)
    rows = env.rows("SELECT account_id, kind FROM account_events WHERE kind='resumed' ORDER BY account_id")
    assert rows == [("ig1", "resumed"), ("ig2", "resumed")]


# ================================================================================================================
# the length of a stop is cfg.block_hours, not a fixed 48 hours
# ================================================================================================================
MINUTE = timedelta(minutes=1)
SETTINGS = [6, 72]  # two non-default block_hours (the default is 48)


def with_hours(env, hours: float) -> None:
    from test_join_gate_nospeech import use_settings

    use_settings(env, block_hours=hours)
    assert env.cfg.block_hours == hours, "setup: the setting took"


@pytest.mark.parametrize("hours", SETTINGS)
@pytest.mark.parametrize("key", ["ig1", MKT])
def test_one_minute_before_the_configured_end_it_is_stopped_and_ended(world, hours, key):
    with_hours(world.env, hours)
    stop(world.env, key, timedelta(hours=hours) - MINUTE)
    st = tick_real(world.desk, one(key))
    res = result_of(st, "r1")
    assert res["ok"] is True and "not stopped" not in res["text"].lower(), res
    assert len(resumed_rows(world.env, key)) == 1


@pytest.mark.parametrize("hours", SETTINGS)
@pytest.mark.parametrize("key", ["ig1", MKT])
def test_one_minute_after_the_configured_end_it_is_not_stopped_and_writes_nothing(world, hours, key):
    with_hours(world.env, hours)
    stop(world.env, key, timedelta(hours=hours) + MINUTE)
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one(key)), "r1")
    assert res["ok"] is True and "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before


@pytest.mark.parametrize("hours", SETTINGS)
def test_the_configured_end_is_strict_for_the_command_too(world, hours):
    with_hours(world.env, hours)
    stop(world.env, "ig1", timedelta(hours=hours))
    before = events_table(world.env)
    res = result_of(tick_real(world.desk, one("ig1")), "r1")
    assert "not stopped" in res["text"].lower() and events_table(world.env) == before


def test_configured_shorter_than_the_default_it_is_not_stopped_although_48_hours_would_still_stop(world):
    with_hours(world.env, 6)
    stop(world.env, "ig1", timedelta(hours=10))
    stop(world.env, MKT, timedelta(hours=10))
    before = events_table(world.env)
    st = tick_real(world.desk, one("ig1", "a"), one(MKT, "m"))
    for cid in ("a", "m"):
        res = result_of(st, cid)
        assert res["ok"] is True and "not stopped" in res["text"].lower(), res
    assert events_table(world.env) == before


def test_configured_longer_than_the_default_it_is_still_stopped_although_48_hours_would_have_ended(world):
    with_hours(world.env, 72)
    stop(world.env, "ig1", timedelta(hours=60))
    stop(world.env, MKT, timedelta(hours=60))
    st = tick_real(world.desk, one("ig1", "a"), one(MKT, "m"))
    for cid in ("a", "m"):
        res = result_of(st, cid)
        assert res["ok"] is True and "not stopped" not in res["text"].lower(), res
    assert [r[0] for r in resumed_rows(world.env)] == ["ig1", MKT]


@pytest.mark.parametrize("hours", SETTINGS)
def test_after_the_command_blocks_no_longer_lists_the_key_under_any_configured_length(world, hours):
    with_hours(world.env, hours)
    stop(world.env, MKT, timedelta(hours=1))
    assert listed(world.tick()) == [MKT], "control"
    tick_real(world.desk, one(MKT))
    assert listed(tick_real(world.desk, one(MKT), now=NOW + timedelta(minutes=5))) == []
