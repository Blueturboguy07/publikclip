"""Regression test: pipeline SQLite helpers must close connections on exit.

On Windows, leaving a sqlite3.Connection open after `with _connect() as conn:`
holds an OS file handle on db.sqlite3 and raises WinError 32 when removing or
moving the home directory.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from publikclip_pipeline.insights import calibration
from publikclip_pipeline.jobs import queue
from publikclip_pipeline.scoring import constants


def test_sqlite_connections_close_so_home_can_be_removed(monkeypatch):
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder) / "home"
        monkeypatch.setenv("PUBLIKCLIP_HOME", str(home))

        job = queue.create_job("file", "sample.mp4", json.dumps({}))
        assert queue.get_job(job.id) is not None
        assert constants.active()["version"] == 1
        assert calibration.tracked() == []

        # On Windows this raises PermissionError (WinError 32) if any handle leaked.
        db_file = home / "db.sqlite3"
        assert db_file.exists()
        db_file.unlink()
        assert not db_file.exists()
