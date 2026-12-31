"""Persistent SQLite MAP-Elites Pareto Archive for the RSI engine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .evaluator import ParetoScore
from .genome import ClipRecipeGenome

_EPS = 1e-9


def _as_vec(score: ParetoScore | Sequence[float] | Mapping[str, Any]) -> tuple[float, float, float, float]:
    if isinstance(score, ParetoScore):
        return score.as_vector()
    if isinstance(score, Mapping):
        return ParetoScore.from_dict(score).as_vector()
    vals = tuple(float(x) for x in score)
    if len(vals) != 4:
        raise ValueError(f"Expected 4D Pareto vector, got {len(vals)} elements.")
    return (vals[0], vals[1], vals[2], vals[3])


def dominates(
    a: ParetoScore | Sequence[float] | Mapping[str, Any],
    b: ParetoScore | Sequence[float] | Mapping[str, Any],
) -> bool:
    """True iff `a` Pareto-dominates `b`: >= on every objective and strictly > on at least one."""
    va, vb = _as_vec(a), _as_vec(b)
    if any(x < y - _EPS for x, y in zip(va, vb)):
        return False
    return any(x > y + _EPS for x, y in zip(va, vb))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ArchiveEntry:
    niche: str
    platform: str
    genome_id: str
    genome: ClipRecipeGenome
    score: ParetoScore
    generation: int
    parent_genome_id: str | None
    created_at: str
    updated_at: str


class RSIArchive:
    """Persistent SQLite MAP-Elites Pareto Archive + Keep/Discard experiment audit log."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS rsi_archive (
                        niche TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        genome_id TEXT NOT NULL,
                        genome_json TEXT NOT NULL,
                        view_rank REAL NOT NULL,
                        breakout_rate REAL NOT NULL,
                        tech_qc REAL NOT NULL,
                        editorial_qc REAL NOT NULL,
                        scalar_score REAL NOT NULL,
                        generation INTEGER NOT NULL DEFAULT 0,
                        parent_genome_id TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (niche, platform, genome_id)
                    );

                    CREATE TABLE IF NOT EXISTS rsi_experiments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        niche TEXT NOT NULL,
                        platform TEXT NOT NULL,
                        parent_genome_id TEXT,
                        candidate_genome_id TEXT NOT NULL,
                        candidate_json TEXT NOT NULL,
                        reflection_trace TEXT NOT NULL,
                        before_score_json TEXT NOT NULL,
                        after_score_json TEXT NOT NULL,
                        decision TEXT NOT NULL,
                        promoted INTEGER NOT NULL,
                        reason TEXT NOT NULL,
                        defects_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_rsi_archive_cell
                        ON rsi_archive (niche, platform, scalar_score DESC);

                    CREATE INDEX IF NOT EXISTS idx_rsi_experiments_cell
                        ON rsi_experiments (niche, platform, id DESC);
                    """
                )
        finally:
            conn.close()

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> ArchiveEntry:
        genome = ClipRecipeGenome.from_json(row["genome_json"])
        score = ParetoScore(
            view_rank=float(row["view_rank"]),
            breakout_rate=float(row["breakout_rate"]),
            tech_qc=float(row["tech_qc"]),
            editorial_qc=float(row["editorial_qc"]),
            scalar=float(row["scalar_score"]),
        )
        return ArchiveEntry(
            niche=str(row["niche"]),
            platform=str(row["platform"]),
            genome_id=str(row["genome_id"]),
            genome=genome,
            score=score,
            generation=int(row["generation"]),
            parent_genome_id=row["parent_genome_id"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def upsert(
        self,
        niche: str,
        platform: str,
        genome: ClipRecipeGenome,
        score: ParetoScore,
        *,
        generation: int = 0,
        parent_genome_id: str | None = None,
    ) -> ArchiveEntry:
        clamped = genome.clamp()
        gid = clamped.genome_id
        now = _utc_now()
        niche_k = str(niche or "general").strip().lower()
        plat_k = str(platform or "all").strip().lower()
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO rsi_archive (
                        niche, platform, genome_id, genome_json,
                        view_rank, breakout_rate, tech_qc, editorial_qc, scalar_score,
                        generation, parent_genome_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(niche, platform, genome_id) DO UPDATE SET
                        genome_json = excluded.genome_json,
                        view_rank = excluded.view_rank,
                        breakout_rate = excluded.breakout_rate,
                        tech_qc = excluded.tech_qc,
                        editorial_qc = excluded.editorial_qc,
                        scalar_score = excluded.scalar_score,
                        generation = MAX(rsi_archive.generation, excluded.generation),
                        parent_genome_id = COALESCE(excluded.parent_genome_id, rsi_archive.parent_genome_id),
                        updated_at = excluded.updated_at
                    """,
                    (
                        niche_k,
                        plat_k,
                        gid,
                        clamped.to_json(),
                        score.view_rank,
                        score.breakout_rate,
                        score.tech_qc,
                        score.editorial_qc,
                        score.scalar,
                        int(generation),
                        parent_genome_id,
                        now,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM rsi_archive WHERE niche = ? AND platform = ? AND genome_id = ?",
                (niche_k, plat_k, gid),
            ).fetchone()
            assert row is not None
            return self._row_to_entry(row)
        finally:
            conn.close()

    def get(self, niche: str, platform: str, genome_id: str) -> ArchiveEntry | None:
        niche_k = str(niche or "general").strip().lower()
        plat_k = str(platform or "all").strip().lower()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM rsi_archive WHERE niche = ? AND platform = ? AND genome_id = ?",
                (niche_k, plat_k, genome_id),
            ).fetchone()
            return self._row_to_entry(row) if row is not None else None
        finally:
            conn.close()

    def list_entries(self, niche: str, platform: str) -> list[ArchiveEntry]:
        niche_k = str(niche or "general").strip().lower()
        plat_k = str(platform or "all").strip().lower()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM rsi_archive
                WHERE niche = ? AND platform = ?
                ORDER BY scalar_score DESC, genome_id ASC
                """,
                (niche_k, plat_k),
            ).fetchall()
            return [self._row_to_entry(r) for r in rows]
        finally:
            conn.close()

    def pareto_front(self, niche: str, platform: str) -> list[ArchiveEntry]:
        """Return all non-dominated archive entries for `(niche, platform)`, best scalar first."""
        entries = self.list_entries(niche, platform)
        front: list[ArchiveEntry] = []
        for cand in entries:
            if any(
                other.genome_id != cand.genome_id and dominates(other.score, cand.score)
                for other in entries
            ):
                continue
            front.append(cand)
        front.sort(key=lambda e: (-e.score.scalar, e.genome_id))
        return front

    def prune_dominated(self, niche: str, platform: str) -> int:
        """Delete entries strictly dominated by another entry in the same `(niche, platform)` cell."""
        niche_k = str(niche or "general").strip().lower()
        plat_k = str(platform or "all").strip().lower()
        entries = self.list_entries(niche_k, plat_k)
        front_ids = {e.genome_id for e in self.pareto_front(niche_k, plat_k)}
        to_remove = [e.genome_id for e in entries if e.genome_id not in front_ids]
        if not to_remove:
            return 0
        conn = self._connect()
        try:
            with conn:
                conn.executemany(
                    "DELETE FROM rsi_archive WHERE niche = ? AND platform = ? AND genome_id = ?",
                    [(niche_k, plat_k, gid) for gid in to_remove],
                )
            return len(to_remove)
        finally:
            conn.close()

    def best_entry(self, niche: str, platform: str) -> ArchiveEntry | None:
        front = self.pareto_front(niche, platform)
        return front[0] if front else None

    def best_genome(self, niche: str, platform: str) -> ClipRecipeGenome | None:
        entry = self.best_entry(niche, platform)
        return entry.genome if entry is not None else None

    def record_experiment(
        self,
        niche: str,
        platform: str,
        *,
        parent_genome_id: str | None,
        candidate_genome: ClipRecipeGenome,
        reflection_trace: str,
        before_score: ParetoScore,
        after_score: ParetoScore,
        decision: str,
        promoted: bool,
        reason: str,
        defects: Sequence[Mapping[str, Any]] = (),
    ) -> int:
        niche_k = str(niche or "general").strip().lower()
        plat_k = str(platform or "all").strip().lower()
        clamped = candidate_genome.clamp()
        now = _utc_now()
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO rsi_experiments (
                        niche, platform, parent_genome_id, candidate_genome_id, candidate_json,
                        reflection_trace, before_score_json, after_score_json,
                        decision, promoted, reason, defects_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        niche_k,
                        plat_k,
                        parent_genome_id,
                        clamped.genome_id,
                        clamped.to_json(),
                        str(reflection_trace),
                        json.dumps(before_score.to_dict(), sort_keys=True),
                        json.dumps(after_score.to_dict(), sort_keys=True),
                        str(decision),
                        1 if promoted else 0,
                        str(reason),
                        json.dumps(list(defects), sort_keys=True),
                        now,
                    ),
                )
                return int(cur.lastrowid)
        finally:
            conn.close()

    def list_experiments(
        self,
        niche: str | None = None,
        platform: str | None = None,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if niche is not None:
            clauses.append("niche = ?")
            params.append(str(niche).strip().lower())
        if platform is not None:
            clauses.append("platform = ?")
            params.append(str(platform).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM rsi_experiments {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": int(r["id"]),
                        "niche": str(r["niche"]),
                        "platform": str(r["platform"]),
                        "parent_genome_id": r["parent_genome_id"],
                        "candidate_genome_id": str(r["candidate_genome_id"]),
                        "candidate": json.loads(r["candidate_json"]),
                        "reflection_trace": str(r["reflection_trace"]),
                        "before_score": json.loads(r["before_score_json"]),
                        "after_score": json.loads(r["after_score_json"]),
                        "decision": str(r["decision"]),
                        "promoted": bool(r["promoted"]),
                        "reason": str(r["reason"]),
                        "defects": json.loads(r["defects_json"]),
                        "created_at": str(r["created_at"]),
                    }
                )
            return out
        finally:
            conn.close()
