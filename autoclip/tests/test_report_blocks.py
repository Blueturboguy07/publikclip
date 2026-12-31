"""The remote status lists every stop that is still in force: status key `blocks` (spec-blocks.md, Part 1).

Written from the spec and the public contract only (autoclip.remote.tick, autoclip.remote.format_status,
autoclip.db.record_event / account_events rows, cfg.block_hours). Nothing here reads the implementation.

What the spec fixes, and how each part is checked:
  1.1 `blocks`: one entry per account key whose stop is still in the future at the tick's `now`, over every
      configured account id (active or not) and the marketplace key `marketplace:contentrewards`.
      Entry {"account", "kind", "detail" (cut to 200), "at" (the event's time), "until" (ISO with a UTC offset)}.
      Order: marketplace first, then accounts in cfg.accounts order. [] when nothing is stopped. A stop that ended
      by time or by a later `resumed` is not listed. Several blocking events: the newest one that precedes `now` and
      is not followed by a `resumed` gives kind, detail and at.
  1.2 A failure while building it never breaks the tick: the error goes to status["errors"], `blocks` is [].
      The tick writes nothing to the database for this key.
  1.3 format_status prints a "blocks:" section, one line per entry with account, kind, until and detail; nothing
      when the list is empty or the key is absent.

Stops are created the way the bot creates them: a blocking event row in account_events (the kinds challenge,
captcha, login_required, action_block block; `resumed` ends a stop). Every boundary is checked on both sides.

Assumptions where the spec is open are marked ASSUMPTION in the test that makes them.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

import pytest

from conftest import make_campaign
from test_join_gate_nospeech import use_settings
from test_remote import NOW, dump
from test_remote_visibility import errors_of, fmt, lines_of, overlay, world  # noqa: F401  (world is a fixture)

MKT = "marketplace:contentrewards"
BLOCK_KINDS = ["challenge", "captcha", "login_required", "action_block"]
HOURS = 48  # the default cfg.block_hours
ENTRY_KEYS = {"account", "kind", "detail", "at", "until"}
FLEET_ORDER = ["ig1", "yt1", "ig_g", "ig_off"]  # the order of cfg.accounts in the shared `world` fleet
EM_DASH = chr(0x2014)


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def stop(world, key: str, ago: timedelta, kind: str = "challenge", detail: str = "") -> datetime:
    """A blocking event `ago` before NOW, written as a row the way the bot's own events are. Returns its time."""
    when = NOW - ago
    world.env.seed.event(key, when, kind, detail)
    return when


def resume(world, key: str, ago: timedelta) -> datetime:
    when = NOW - ago
    world.env.seed.event(key, when, "resumed", "owner cleared it by hand")
    return when


def blocks_of(st: dict) -> list:
    assert "blocks" in st, f"status has no 'blocks' key: {sorted(st)}"
    return st["blocks"]


def listed(st: dict) -> list[str]:
    return [e["account"] for e in blocks_of(st)]


def entry_of(st: dict, key: str) -> dict:
    found = [e for e in blocks_of(st) if e["account"] == key]
    assert len(found) == 1, f"expected exactly one entry for {key}, got {blocks_of(st)}"
    return found[0]


def parse(text: str) -> datetime:
    assert isinstance(text, str), text
    dt = datetime.fromisoformat(text)
    assert dt.tzinfo is not None and dt.utcoffset() is not None, f"{text!r} has no UTC offset"
    return dt


def events_table(world) -> list[tuple]:
    return world.env.rows("SELECT * FROM account_events ORDER BY rowid")


# ================================================================================================================
# 1.1 the shape of the key
# ================================================================================================================
def test_a_tick_with_nothing_stopped_has_blocks_as_an_empty_list(world):
    world.baseline()
    st = world.tick()
    assert blocks_of(st) == []
    assert errors_of(st) == []


def test_a_marketplace_stop_is_listed_with_the_five_documented_fields(world):
    at = stop(world, MKT, timedelta(hours=2), "login_required", "page showed sign in links")
    st = world.tick()
    assert len(blocks_of(st)) == 1
    e = blocks_of(st)[0]
    assert set(e) == ENTRY_KEYS, e
    assert e["account"] == MKT
    assert e["kind"] == "login_required"
    assert e["detail"] == "page showed sign in links"
    assert parse(e["at"]) == at
    assert parse(e["until"]) == at + timedelta(hours=HOURS)
    assert all(isinstance(e[k], str) for k in ENTRY_KEYS)
    assert errors_of(st) == []


def test_an_account_stop_is_listed_the_same_way(world):
    at = stop(world, "ig1", timedelta(hours=5), "action_block", "Try again later")
    e = entry_of(world.tick(), "ig1")
    assert set(e) == ENTRY_KEYS
    assert (e["kind"], e["detail"]) == ("action_block", "Try again later")
    assert parse(e["at"]) == at and parse(e["until"]) == at + timedelta(hours=HOURS)


@pytest.mark.parametrize("kind", BLOCK_KINDS)
def test_every_blocking_kind_makes_a_listed_stop_for_an_account_and_the_marketplace(world, kind):
    stop(world, "yt1", timedelta(hours=3), kind, "x")
    stop(world, MKT, timedelta(hours=3), kind, "y")
    st = world.tick()
    assert entry_of(st, "yt1")["kind"] == kind
    assert entry_of(st, MKT)["kind"] == kind


@pytest.mark.parametrize("kind", ["resumed", "niche_change", "note"])
def test_an_event_that_is_not_a_blocking_kind_lists_nothing(world, kind):
    world.env.seed.event("ig1", NOW - timedelta(hours=2), kind, "not a stop")
    world.env.seed.event(MKT, NOW - timedelta(hours=2), kind, "not a stop")
    assert blocks_of(world.tick()) == []


def test_until_is_the_event_time_plus_block_hours_and_carries_a_utc_offset(world):
    at = stop(world, "ig1", timedelta(hours=1))
    e = entry_of(world.tick(), "ig1")
    until = parse(e["until"])
    assert until.utcoffset() == timedelta(0)
    assert until - parse(e["at"]) == timedelta(hours=world.env.cfg.block_hours) == timedelta(hours=HOURS)
    assert until == at + timedelta(hours=48)


def test_until_follows_a_configured_block_hours(world):
    use_settings(world.env, block_hours=24)
    assert world.env.cfg.block_hours == 24, "setup: the setting took"
    at = stop(world, "ig1", timedelta(hours=1))
    e = entry_of(world.tick(), "ig1")
    assert parse(e["until"]) == at + timedelta(hours=24)
    # with 24 hours a stop that began 30 hours ago is already over (control: with 48 it would still be listed)
    stop(world, "yt1", timedelta(hours=30))
    assert "yt1" not in listed(world.tick())


# ================================================================================================================
# 1.1 which stops are listed: the end of a stop, both ways
# ================================================================================================================
def test_a_stop_one_second_before_its_end_is_listed(world):
    stop(world, "ig1", timedelta(hours=HOURS) - timedelta(seconds=1))
    assert "ig1" in listed(world.tick())


def test_a_stop_that_ends_exactly_now_is_not_listed(world):
    # ASSUMPTION: "still in the future" is strict, so until == now is already over
    stop(world, "ig1", timedelta(hours=HOURS))
    assert "ig1" not in listed(world.tick())


def test_a_stop_one_second_after_its_end_is_not_listed(world):
    stop(world, "ig1", timedelta(hours=HOURS, seconds=1))
    assert "ig1" not in listed(world.tick())


def test_the_same_stop_is_listed_on_an_earlier_tick_and_gone_on_a_later_one(world):
    at = stop(world, MKT, timedelta(hours=10))
    until = at + timedelta(hours=HOURS)
    assert MKT in listed(world.tick(now=until - timedelta(minutes=1)))
    assert MKT not in listed(world.tick(now=until + timedelta(minutes=1)))


def test_a_marketplace_stop_follows_the_same_end_rule(world):
    stop(world, MKT, timedelta(hours=HOURS) - timedelta(seconds=1))
    assert MKT in listed(world.tick())
    world.env.conn.execute("DELETE FROM account_events")
    world.env.conn.commit()
    stop(world, MKT, timedelta(hours=HOURS, seconds=1))
    assert blocks_of(world.tick()) == []


# ================================================================================================================
# 1.1 ended by `resumed`
# ================================================================================================================
def test_a_resumed_event_after_the_block_ends_the_stop_early(world):
    stop(world, "ig1", timedelta(hours=10), "challenge", "checkpoint")
    assert "ig1" in listed(world.tick()), "control: without the resumed event it is listed"
    resume(world, "ig1", timedelta(hours=1))
    assert "ig1" not in listed(world.tick())


def test_a_resumed_event_ends_a_marketplace_stop_too(world):
    stop(world, MKT, timedelta(hours=10), "login_required", "sign in")
    assert MKT in listed(world.tick()), "control"
    resume(world, MKT, timedelta(minutes=30))
    assert blocks_of(world.tick()) == []


def test_a_resumed_event_older_than_the_block_changes_nothing(world):
    resume(world, "ig1", timedelta(hours=11))
    stop(world, "ig1", timedelta(hours=10))
    assert "ig1" in listed(world.tick())


def test_a_resumed_event_of_another_account_does_not_end_the_stop(world):
    stop(world, "ig1", timedelta(hours=10))
    stop(world, "yt1", timedelta(hours=10))
    resume(world, "yt1", timedelta(hours=1))
    st = world.tick()
    assert listed(st) == ["ig1"]


def test_resuming_an_account_does_not_end_the_marketplace_stop_and_the_other_way_round(world):
    stop(world, MKT, timedelta(hours=10))
    stop(world, "ig1", timedelta(hours=10))
    resume(world, "ig1", timedelta(hours=1))
    assert listed(world.tick()) == [MKT]
    world.env.conn.execute("DELETE FROM account_events WHERE kind='resumed'")
    world.env.conn.commit()
    resume(world, MKT, timedelta(hours=1))
    assert listed(world.tick()) == ["ig1"]


def test_block_then_resumed_then_a_new_block_lists_the_new_block(world):
    stop(world, "ig1", timedelta(hours=20), "challenge", "first one")
    resume(world, "ig1", timedelta(hours=15))
    newer = stop(world, "ig1", timedelta(hours=3), "action_block", "second one")
    e = entry_of(world.tick(), "ig1")
    assert (e["kind"], e["detail"]) == ("action_block", "second one")
    assert parse(e["at"]) == newer and parse(e["until"]) == newer + timedelta(hours=HOURS)


def test_a_resumed_event_after_a_stop_that_already_ended_by_time_lists_nothing(world):
    stop(world, "ig1", timedelta(hours=60))
    resume(world, "ig1", timedelta(hours=1))
    assert blocks_of(world.tick()) == []


# ================================================================================================================
# 1.1 several blocking events: the newest one that precedes now
# ================================================================================================================
def test_the_newest_blocking_event_gives_kind_detail_at_and_until(world):
    stop(world, "ig1", timedelta(hours=30), "challenge", "older detail")
    newer = stop(world, "ig1", timedelta(hours=5), "action_block", "newer detail")
    e = entry_of(world.tick(), "ig1")
    assert (e["kind"], e["detail"]) == ("action_block", "newer detail")
    assert parse(e["at"]) == newer and parse(e["until"]) == newer + timedelta(hours=HOURS)
    assert len([x for x in blocks_of(world.tick()) if x["account"] == "ig1"]) == 1, "one entry per key"


def test_the_newest_event_wins_by_event_time_not_by_insert_order(world):
    newer = stop(world, "ig1", timedelta(hours=5), "action_block", "newer detail")  # inserted first
    stop(world, "ig1", timedelta(hours=30), "challenge", "older detail")  # inserted second, but older
    e = entry_of(world.tick(), "ig1")
    assert (e["kind"], e["detail"]) == ("action_block", "newer detail")
    assert parse(e["at"]) == newer


def test_an_old_ended_block_does_not_hide_a_newer_one_and_the_old_one_is_never_shown(world):
    stop(world, "ig1", timedelta(hours=100), "captcha", "very old")
    newer = stop(world, "ig1", timedelta(hours=2), "login_required", "fresh")
    st = world.tick()
    assert [(e["kind"], e["detail"]) for e in blocks_of(st)] == [("login_required", "fresh")]
    assert parse(blocks_of(st)[0]["at"]) == newer


def test_an_older_stop_still_in_force_is_shown_when_it_is_the_only_one_before_now(world):
    # ASSUMPTION: a blocking event stamped after `now` does not "precede now", so it never gives kind, detail or at
    older = stop(world, "ig1", timedelta(hours=10), "challenge", "the one before now")
    world.env.seed.event("ig1", NOW + timedelta(hours=1), "action_block", "stamped in the future")
    e = entry_of(world.tick(), "ig1")
    assert (e["kind"], e["detail"]) == ("challenge", "the one before now")
    assert parse(e["at"]) == older


def test_a_non_blocking_event_after_the_block_does_not_replace_its_kind_or_detail(world):
    at = stop(world, "ig1", timedelta(hours=10), "challenge", "checkpoint page")
    world.env.seed.event("ig1", NOW - timedelta(hours=2), "note", "owner looked at it")
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "niche_change", "new niche")
    e = entry_of(world.tick(), "ig1")
    assert (e["kind"], e["detail"]) == ("challenge", "checkpoint page")
    assert parse(e["at"]) == at


def test_two_stops_on_one_key_and_one_on_another_give_one_entry_each(world):
    stop(world, MKT, timedelta(hours=9), "challenge", "m1")
    stop(world, MKT, timedelta(hours=4), "login_required", "m2")
    stop(world, "yt1", timedelta(hours=6), "action_block", "y1")
    st = world.tick()
    assert listed(st) == [MKT, "yt1"]
    assert entry_of(st, MKT)["detail"] == "m2" and entry_of(st, "yt1")["detail"] == "y1"


# ================================================================================================================
# 1.1 which keys are covered, and the order
# ================================================================================================================
def test_every_configured_account_is_covered_active_or_not(world):
    for key in FLEET_ORDER:
        stop(world, key, timedelta(hours=4))
    assert [a.id for a in world.env.cfg.accounts] == FLEET_ORDER, "setup: the fleet order"
    st = world.tick()
    assert sorted(listed(st)) == sorted(FLEET_ORDER)
    assert entry_of(st, "ig_off")["kind"] == "challenge", "the switched off account's stop is listed too"


def test_an_inactive_account_stop_is_listed_on_its_own(world):
    stop(world, "ig_off", timedelta(hours=4), "action_block", "inactive but stopped")
    assert listed(world.tick()) == ["ig_off"]


def test_the_marketplace_key_comes_first_then_accounts_in_config_order(world):
    # inserted in a scrambled order, on purpose
    stop(world, "ig_off", timedelta(hours=4))
    stop(world, "yt1", timedelta(hours=9))
    stop(world, MKT, timedelta(hours=20))
    stop(world, "ig1", timedelta(hours=1))
    stop(world, "ig_g", timedelta(hours=7))
    st = world.tick()
    assert listed(st) == [MKT, "ig1", "yt1", "ig_g", "ig_off"]


def test_the_order_does_not_depend_on_how_recent_the_stops_are(world):
    stop(world, MKT, timedelta(hours=1))
    stop(world, "ig1", timedelta(hours=40))
    stop(world, "yt1", timedelta(hours=2))
    assert listed(world.tick()) == [MKT, "ig1", "yt1"]


def test_an_account_that_is_not_configured_is_never_listed(world):
    stop(world, "ghost_account", timedelta(hours=4))
    stop(world, "ig1", timedelta(hours=4))
    assert listed(world.tick()) == ["ig1"]


# ================================================================================================================
# 1.1 detail is cut to 200 characters
# ================================================================================================================
def _detail_after(world, detail: str) -> str:
    world.env.conn.execute("DELETE FROM account_events")
    world.env.conn.commit()
    stop(world, MKT, timedelta(hours=1), "login_required", detail)
    return entry_of(world.tick(), MKT)["detail"]


def test_a_detail_of_exactly_200_characters_is_kept_whole(world):
    detail = "".join(chr(ord("a") + i % 26) for i in range(200))
    assert _detail_after(world, detail) == detail


def test_a_detail_of_201_characters_is_cut_to_200(world):
    detail = "".join(chr(ord("a") + i % 26) for i in range(201))
    out = _detail_after(world, detail)
    assert len(out) == 200
    assert out == detail[:200]


def test_a_very_long_detail_is_cut_to_its_first_200_characters(world):
    detail = ("sign in page text " * 100).strip()
    out = _detail_after(world, detail)
    assert len(out) == 200 and out == detail[:200]


def test_a_199_character_detail_is_untouched(world):
    detail = "x" * 198 + "y"
    assert _detail_after(world, detail) == detail


def test_an_empty_detail_is_an_empty_string_not_a_missing_field(world):
    stop(world, "ig1", timedelta(hours=1), "challenge", "")
    e = entry_of(world.tick(), "ig1")
    assert e["detail"] == "" and set(e) == ENTRY_KEYS


def test_the_cut_applies_to_account_entries_too(world):
    stop(world, "ig1", timedelta(hours=1), "challenge", "z" * 500)
    assert entry_of(world.tick(), "ig1")["detail"] == "z" * 200


# ================================================================================================================
# 1.2 read only, and the guard
# ================================================================================================================
def test_the_tick_writes_nothing_to_the_database_for_blocks(world):
    stop(world, MKT, timedelta(hours=3), "login_required", "sign in")
    stop(world, "ig1", timedelta(hours=3), "challenge", "checkpoint")
    resume(world, "yt1", timedelta(hours=1))
    before_events, before = events_table(world), world.snapshot()
    st = world.tick()
    assert listed(st) == [MKT, "ig1"], "setup: the stops were reported"
    assert events_table(world) == before_events, "no event row was added, changed or removed"
    assert world.snapshot() == before
    world.tick(now=NOW + timedelta(minutes=5))
    assert events_table(world) == before_events


def test_a_second_tick_reports_the_same_blocks(world):
    stop(world, MKT, timedelta(hours=3), "login_required", "sign in")
    stop(world, "yt1", timedelta(hours=8), "action_block", "slow down")
    first = world.tick()["blocks"]
    assert first and world.tick()["blocks"] == first


def test_listing_blocks_never_opens_a_browser_or_the_network(world, browser, guards):
    stop(world, MKT, timedelta(hours=3))
    assert listed(world.tick()) == [MKT]
    assert browser.touched is False
    assert guards.net == [] and guards.proc == []


def _with_everything(world) -> dict:
    world.baseline()
    world.env.seed.campaign(make_campaign(id="cr-seed"))
    world.published("ig1", NOW - timedelta(hours=5), "cr-base")
    stop(world, MKT, timedelta(hours=3), "login_required", "sign in")
    st = world.tick()
    assert errors_of(st) == [] and listed(st) == [MKT], "setup: healthy, one stop listed"
    return st


def test_blocks_failing_to_read_the_events_leaves_an_empty_list_an_errors_entry_and_the_tick_alive(world):
    healthy = _with_everything(world)
    world.env.conn.execute("DROP TABLE account_events")
    world.env.conn.commit()
    st = world.tick()
    assert st["blocks"] is None  # AD28
    assert errors_of(st), "the failure becomes an entry in status['errors']"
    assert set(st) == set(healthy), "no other key goes missing"
    assert st["campaigns"] == healthy["campaigns"] and st["recent_posts"] == healthy["recent_posts"]
    assert st["schema"] == 1
    assert world.desk.status_file.exists()


def test_a_failing_blocks_section_is_still_written_and_published_as_an_empty_list(world):
    _with_everything(world)
    world.env.conn.execute("DROP TABLE account_events")
    world.env.conn.commit()
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert on_disk["blocks"] is None  # AD28
    assert len(world.desk.publish.calls) >= 1


def test_commands_still_run_while_blocks_fails(world):
    _with_everything(world)
    world.env.conn.execute("DROP TABLE account_events")
    world.env.conn.commit()
    world.desk.send({"id": "g-1", "action": "clean", "args": []})
    st = world.tick()
    assert world.desk.runner.actions == ["clean"] and st["blocks"] is None  # AD28


def test_a_healthy_tick_after_a_failed_one_lists_the_stops_again(world):
    _with_everything(world)
    world.env.conn.execute("ALTER TABLE account_events RENAME TO account_events_off")
    world.env.conn.commit()
    assert world.tick()["blocks"] is None  # AD28
    world.env.conn.execute("ALTER TABLE account_events_off RENAME TO account_events")
    world.env.conn.commit()
    assert listed(world.tick(now=NOW + timedelta(minutes=5))) == [MKT]


# ================================================================================================================
# 1.3 format_status
# ================================================================================================================
def entry(account, kind="login_required", detail="page showed sign in links",
          at="2026-12-01T10:00:00+00:00", until="2026-12-03T10:00:00+00:00"):
    return {"account": account, "kind": kind, "detail": detail, "at": at, "until": until}


def section(text: str, header: str = "blocks:") -> list[str]:
    """The indented lines that follow the header line, up to the next line that is not indented."""
    out = lines_of(text)
    idx = [i for i, ln in enumerate(out) if ln.strip() == header or ln.startswith(header)]
    assert idx, f"{header!r} missing from:\n" + "\n".join(out)
    rows = []
    for ln in out[idx[0] + 1:]:
        if not ln.startswith(" "):
            break
        rows.append(ln)
    return rows


def shows_time(line: str, iso_text: str) -> bool:
    """The time is printed as is, or shortened to its date and minute (the spec only says "until")."""
    dt = parse(iso_text)
    return iso_text in line or (dt.strftime("%Y-%m-%d") in line and dt.strftime("%H:%M") in line)


def test_the_blocks_section_has_one_line_per_entry_with_account_kind_until_and_detail(world):
    entries = [entry(MKT, "login_required", "page showed sign in links"),
               entry("ig1", "action_block", "Try again later", until="2026-12-04T09:30:00+00:00")]
    rows = section(fmt(overlay(world, blocks=entries)))
    assert len(rows) == 2
    for line, e in zip(rows, entries):
        assert e["account"] in line and e["kind"] in line and e["detail"] in line, line
        assert shows_time(line, e["until"]), f"until missing from {line!r}"


def test_the_lines_follow_the_order_of_the_entries(world):
    entries = [entry(MKT, "login_required", "d-one"), entry("yt1", "challenge", "d-two"),
               entry("ig_off", "captcha", "d-three")]
    rows = section(fmt(overlay(world, blocks=entries)))
    assert [next(e["account"] for e in entries if e["account"] in r) for r in rows] == [MKT, "yt1", "ig_off"]
    assert "d-one" in rows[0] and "d-two" in rows[1] and "d-three" in rows[2]


def test_a_single_entry_prints_exactly_one_line_even_with_a_long_detail(world):
    e = entry("ig1", "challenge", "w" * 200)
    rows = section(fmt(overlay(world, blocks=[e])))
    assert len(rows) == 1 and "w" * 200 in rows[0]


def test_no_blocks_section_when_the_list_is_empty(world):
    assert "blocks:" not in fmt(overlay(world, blocks=[]))


def test_no_blocks_section_when_the_key_is_absent(world):
    st = {k: v for k, v in world.tick().items() if k != "blocks"}
    assert "blocks" not in st
    assert "blocks:" not in fmt(st)


def test_an_empty_list_formats_exactly_like_a_status_without_the_key(world):
    world.baseline()
    full = world.tick()
    with_empty, without = dict(full, blocks=[]), {k: v for k, v in full.items() if k != "blocks"}
    assert fmt(with_empty) == fmt(without)


def test_a_status_with_blocks_is_the_old_summary_plus_the_new_section_only(world):
    world.baseline()
    base = {k: v for k, v in world.tick().items() if k != "blocks"}
    plain = lines_of(fmt(base))
    withb = lines_of(fmt(dict(base, blocks=[entry(MKT), entry("ig1", "challenge", "checkpoint")])))
    added = [ln for ln in withb if ln not in plain]
    assert added, "the new summary adds lines"
    assert [ln for ln in withb if ln in plain] == plain, "every old line is still there, in order"
    assert any(ln.strip().startswith("blocks:") for ln in added)
    assert len(added) == 3, f"the header and one line per entry, nothing else: {added}"


def test_the_summary_of_a_real_tick_names_the_stop(world):
    at = stop(world, MKT, timedelta(hours=2), "login_required", "sign in links on the campaign page")
    st = world.tick()
    rows = section(fmt(st))
    assert len(rows) == 1
    assert MKT in rows[0] and "login_required" in rows[0] and "sign in links on the campaign page" in rows[0]
    assert shows_time(rows[0], blocks_of(st)[0]["until"])
    assert parse(blocks_of(st)[0]["until"]) == at + timedelta(hours=HOURS)


def test_the_summary_of_a_real_tick_with_no_stop_has_no_blocks_section(world):
    world.baseline()
    assert "blocks:" not in fmt(world.tick())


def test_the_blocks_section_holds_no_em_dash(world):
    stop(world, MKT, timedelta(hours=2), "login_required", "sign in")
    rows = section(fmt(world.tick()))
    assert rows and all(EM_DASH not in r for r in rows)
    assert EM_DASH not in dump(world.tick()["blocks"])


def test_the_status_json_on_disk_carries_the_blocks(world):
    stop(world, "ig1", timedelta(hours=2), "action_block", "slow down")
    world.tick()
    on_disk = json.loads(world.desk.status_file.read_text(encoding="utf-8"))
    assert [e["account"] for e in on_disk["blocks"]] == ["ig1"]
    assert re.search(r"[+-]\d\d:\d\d$", on_disk["blocks"][0]["until"]) or on_disk["blocks"][0]["until"].endswith("Z")


# ================================================================================================================
# the length of a stop is cfg.block_hours, not a fixed 48 hours
# ================================================================================================================
MINUTE = timedelta(minutes=1)
SETTINGS = [6, 72]  # two non-default block_hours (the default is 48)


def with_hours(world, hours: float) -> None:
    use_settings(world.env, block_hours=hours)
    assert world.env.cfg.block_hours == hours, "setup: the setting took"


@pytest.mark.parametrize("hours", SETTINGS)
@pytest.mark.parametrize("key", [MKT, "ig1", "ig_off"])
def test_until_is_the_event_time_plus_the_configured_block_hours(world, hours, key):
    with_hours(world, hours)
    at = stop(world, key, timedelta(hours=1), "action_block", "x")
    e = entry_of(world.tick(), key)
    assert parse(e["until"]) == at + timedelta(hours=hours)
    assert parse(e["at"]) == at


@pytest.mark.parametrize("hours", SETTINGS)
@pytest.mark.parametrize("key", [MKT, "yt1"])
def test_one_minute_before_the_configured_end_the_stop_is_listed_and_one_minute_after_it_is_not(world, hours, key):
    with_hours(world, hours)
    at = stop(world, key, timedelta(hours=1))
    until = at + timedelta(hours=hours)
    before = entry_of(world.tick(now=until - MINUTE), key)
    assert parse(before["until"]) == until
    assert key not in listed(world.tick(now=until + MINUTE))


@pytest.mark.parametrize("hours", SETTINGS)
def test_the_end_is_strict_at_the_configured_length_too(world, hours):
    with_hours(world, hours)
    at = stop(world, "ig1", timedelta(hours=1))
    until = at + timedelta(hours=hours)
    assert "ig1" in listed(world.tick(now=until - timedelta(seconds=1)))
    assert "ig1" not in listed(world.tick(now=until))


@pytest.mark.parametrize("hours", SETTINGS)
def test_a_resumed_event_still_ends_a_stop_of_any_configured_length(world, hours):
    with_hours(world, hours)
    stop(world, MKT, timedelta(hours=1))
    assert MKT in listed(world.tick()), "control"
    resume(world, MKT, timedelta(minutes=10))
    assert MKT not in listed(world.tick())


def test_configured_shorter_than_the_default_the_stop_is_over_although_48_hours_would_still_stop(world):
    with_hours(world, 6)
    stop(world, MKT, timedelta(hours=10), "login_required", "sign in")
    stop(world, "ig1", timedelta(hours=10))
    assert blocks_of(world.tick()) == [], "10 hours is past a 6 hour stop (the default 48 would still list both)"


def test_configured_longer_than_the_default_the_stop_is_still_listed_although_48_hours_would_have_ended(world):
    with_hours(world, 72)
    at = stop(world, MKT, timedelta(hours=60), "login_required", "sign in")
    stop(world, "ig1", timedelta(hours=60))
    st = world.tick()
    assert listed(st) == [MKT, "ig1"], "60 hours is inside a 72 hour stop (the default 48 would have ended both)"
    assert parse(entry_of(st, MKT)["until"]) == at + timedelta(hours=72)


@pytest.mark.parametrize("hours", SETTINGS)
def test_the_blocks_section_prints_the_configured_until(world, hours):
    with_hours(world, hours)
    at = stop(world, MKT, timedelta(hours=1), "login_required", "sign in links")
    st = world.tick()
    rows = section(fmt(st))
    assert len(rows) == 1 and shows_time(rows[0], st["blocks"][0]["until"])
    assert parse(st["blocks"][0]["until"]) == at + timedelta(hours=hours)
