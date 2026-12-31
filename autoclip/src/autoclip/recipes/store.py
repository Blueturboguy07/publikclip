"""Tables of viral recipes (docs/INVARIANTS.md, VR stored fields). Additive; nothing else is written here."""

from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS recipe_refs(
  id TEXT PRIMARY KEY, subject TEXT NOT NULL, campaign_id TEXT, url TEXT NOT NULL, platform TEXT NOT NULL,
  account TEXT NOT NULL DEFAULT '', account_url TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
  thumbnail_url TEXT NOT NULL DEFAULT '', views INTEGER, published_at TEXT, duration_s REAL,
  usual_views REAL, usual_n INTEGER NOT NULL DEFAULT 0, ratio REAL, read_at TEXT NOT NULL,
  found_by TEXT NOT NULL DEFAULT '', measured_json TEXT, opinion_json TEXT, opinion_model TEXT,
  analysed_at TEXT, match_video TEXT, match_start_s REAL, match_end_s REAL, match_share REAL, screened INTEGER, about INTEGER,
  UNIQUE(subject, url));
CREATE INDEX IF NOT EXISTS idx_recipe_refs_url ON recipe_refs(url);
CREATE TABLE IF NOT EXISTS recipe_uses(
  clip_id TEXT PRIMARY KEY, recipe_id TEXT NOT NULL, campaign_id TEXT, video_key TEXT NOT NULL,
  start_s REAL, end_s REAL, created_at TEXT NOT NULL, score REAL, scored_at TEXT);
CREATE INDEX IF NOT EXISTS idx_recipe_uses_video ON recipe_uses(video_key);
"""


def has_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recipe_refs'").fetchone() is not None


def ready(conn: sqlite3.Connection) -> bool:
    """True when the tables exist with the columns the readers need."""
    return has_tables(conn) and "about" in {r[1] for r in conn.execute("PRAGMA table_info(recipe_refs)")}


def ensure(conn: sqlite3.Connection) -> None:
    if not has_tables(conn):
        conn.executescript(SCHEMA)
        conn.commit()
    elif not ready(conn):
        conn.execute("ALTER TABLE recipe_refs ADD COLUMN about INTEGER")
        conn.commit()


def upsert(conn: sqlite3.Connection, row: dict) -> None:
    """Numbers are replaced by the newest read; an analysis already stored is kept."""
    cols = list(row)
    keep = ("id", "subject", "url")
    conn.execute(
        f"INSERT INTO recipe_refs({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
        f"ON CONFLICT(subject, url) DO UPDATE SET "
        + ",".join(f"{c}=excluded.{c}" for c in cols if c not in keep),
        [row[c] for c in cols])
    conn.commit()


def update(conn: sqlite3.Connection, ref_id: str, values: dict) -> None:
    conn.execute(f"UPDATE recipe_refs SET {','.join(f'{c}=?' for c in values)} WHERE id=?",
                 [*values.values(), ref_id])
    conn.commit()


def get(conn: sqlite3.Connection, ref_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM recipe_refs WHERE id=?", (ref_id,)).fetchone()
    return dict(r) if r is not None else None


def refs(conn: sqlite3.Connection, where: str = "1", args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(f"SELECT * FROM recipe_refs WHERE {where}", args)]


def scores(conn: sqlite3.Connection, recipe_id: str) -> list[float]:
    return [float(r[0]) for r in conn.execute(
        "SELECT score FROM recipe_uses WHERE recipe_id=? AND score IS NOT NULL", (recipe_id,))]
