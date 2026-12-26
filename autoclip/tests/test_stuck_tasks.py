"""autoclip.stuck: a hung loop or fixer is restarted, a working one never is."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from autoclip import config, db, stuck

NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
LOOP = (11, r'"C:\x\.venv\Scripts\autoclip.exe" loop')
FIXER = (12, r"C:\x\.venv\Scripts\python.exe -m autoclip fixes watch")


@pytest.fixture
def desk(tmp_path):
    cfg = config.load(tmp_path)
    conn = db.connect(cfg)
    calls = []

    def look(at, procs=(LOOP, FIXER), busy=False):
        return stuck.check(
            conn, cfg, at, procs=lambda: list(procs), loop_pids=lambda t: [p for p, c in t if c.endswith("loop")],
            stop=lambda name, pids: calls.append(("stop", name, list(pids))),
            start=lambda name: (calls.append(("start", name)), (True, "started"))[1], busy_fixer=lambda _h: busy)

    yield SimpleNamespace(cfg=cfg, conn=conn, calls=calls, look=look)
    conn.close()


def beat(desk, key, ago):
    db.kv_set(desk.conn, key, (NOW - ago).isoformat())


def test_stale_loop_is_restarted_at_the_second_look(desk):
    beat(desk, "heartbeat", timedelta(minutes=45))
    assert desk.look(NOW) == [] and desk.calls == []
    assert desk.look(NOW + timedelta(minutes=5)) == []
    out = desk.look(NOW + timedelta(minutes=10))
    assert [d["task"] for d in out] == ["loop"]
    assert desk.calls == [("stop", "loop", [11]), ("start", "loop")]


def test_fresh_or_moving_or_unknown_heartbeat_is_left_alone(desk):
    assert desk.look(NOW) == []  # no heartbeat at all
    beat(desk, "heartbeat", timedelta(minutes=20))
    desk.look(NOW)
    beat(desk, "heartbeat", timedelta(minutes=45))
    desk.look(NOW)
    beat(desk, "heartbeat", timedelta(minutes=40))  # it moved between the looks
    assert desk.look(NOW + timedelta(minutes=10)) == []
    assert desk.calls == []


@pytest.mark.parametrize("cmd", [
    r'"C:\x\publikclip.exe" --jsonl run D:\a.mp4', r"C:\tools\ffmpeg.exe -i a.mp4", "{profiles}",
])
def test_render_or_post_in_progress_is_never_cut(desk, cmd):
    cmd = cmd.replace("{profiles}", f"chrome.exe --user-data-dir={desk.cfg.home / 'profiles' / 'ig_x'}")
    beat(desk, "heartbeat", timedelta(hours=3))
    desk.look(NOW, procs=(LOOP, (13, cmd)))
    assert desk.look(NOW + timedelta(minutes=10), procs=(LOOP, (13, cmd))) == []
    assert desk.calls == []


def test_fixer_is_restarted_unless_a_fix_runs(desk):
    beat(desk, "fixer:heartbeat", timedelta(hours=2))
    desk.look(NOW)
    assert desk.look(NOW + timedelta(minutes=10), busy=True) == []
    assert [d["task"] for d in desk.look(NOW + timedelta(minutes=15))] == ["fixer"]
    assert desk.calls == [("stop", "fixer", [12]), ("start", "fixer")]


def test_pause_and_unreadable_process_list_do_nothing(desk):
    beat(desk, "heartbeat", timedelta(hours=1))
    desk.look(NOW)
    assert desk.look(NOW + timedelta(minutes=10), procs=()) == []
    desk.cfg.pause_file.write_text("x")
    assert desk.look(NOW + timedelta(minutes=10)) == []
    assert desk.calls == []


def test_restarts_are_limited_per_day(desk):
    base = NOW.replace(hour=1)
    db.kv_set(desk.conn, "heartbeat", (base - timedelta(hours=1)).isoformat())
    for k in range(12):
        desk.look(base + timedelta(minutes=10 * k))
    assert len([c for c in desk.calls if c[0] == "start"]) == stuck.MAX_PER_DAY
