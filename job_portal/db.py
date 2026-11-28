"""SQLite access. One connection factory, WAL mode, row objects by name.

`init_db()` applies schema.sql idempotently and is safe to call on every run.
Because SQLite's `CREATE TABLE IF NOT EXISTS` silently ignores new columns on
an existing table, additive schema changes are also declared in `_ADDED_COLUMNS`
and applied with ALTER TABLE - that is what lets an existing database (or one
restored onto a new server) pick up a column added in a later version.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import textmatch

SCHEMA = Path(__file__).resolve().parent / "schema.sql"

# (table, column, SQL type + default). Append only - never remove an entry, or
# databases that skipped a version will miss the column entirely.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("postings", "workplace_type", "TEXT"),
    ("postings", "comp_min", "INTEGER"),
    ("postings", "comp_max", "INTEGER"),
    ("postings", "comp_currency", "TEXT"),
    ("postings", "countries", "TEXT"),
    ("boards", "sweep_status", "TEXT"),
    ("boards", "sweep_status_reason", "TEXT"),
    ("boards", "sweep_status_at", "TEXT"),
    ("boards", "last_observed_count", "INTEGER"),
    ("boards", "last_failure_kind", "TEXT"),
    ("runs", "postings_open", "INTEGER"),
    ("users", "auth_version", "INTEGER NOT NULL DEFAULT 0"),
    ("postings", "dedupe_fingerprint", "TEXT"),
    # Flockara unified identity (2026-09-20). managed = created by Flockara sign
    # in (no password of its own, skipped by the legacy login lookup). The epoch
    # is bumped by Flockara to end only Flockara minted sessions for that user.
    ("users", "flockara_managed", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "flockara_sso_epoch", "INTEGER NOT NULL DEFAULT 0"),
    # Work authorization signals (citizenship, clearance, sponsorship, E-Verify),
    # see workauth.py. Filled at ingest; backfill_work_auth.py for existing rows.
    ("postings", "work_auth", "INTEGER"),
)


WAL_SIZE_LIMIT = 1024 ** 3


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    # A checkpoint reuses the WAL file but never shrinks it, so one huge write
    # (a VACUUM, a failed one included) left a 27 GB WAL behind on 2026-10-18.
    # This trims it back to 1 GB whenever a checkpoint resets the log.
    conn.execute(f"PRAGMA journal_size_limit = {WAL_SIZE_LIMIT}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    textmatch.register(conn)  # wordhit(), used by search's keyword clauses
    return conn


def _existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply additive column migrations. Returns what it added."""
    applied = []
    for table, column, decl in _ADDED_COLUMNS:
        cols = _existing_columns(conn, table)
        if cols and column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            applied.append(f"{table}.{column}")
    if applied:
        conn.commit()
    return applied


# Indexes the query planner only picks once it has statistics for them. A
# database that keeps statistics (sqlite_stat1, from an earlier ANALYZE) but has
# none for one of these would keep ignoring it, so it is analyzed once, on its
# own; nothing else's statistics change.
_ANALYZE_ONCE = ("idx_postings_lookup",)


def _analyze_new_indexes(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone():
        return
    for idx in _ANALYZE_ONCE:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (idx,)).fetchone()
        has_stats = conn.execute("SELECT 1 FROM sqlite_stat1 WHERE idx = ?", (idx,)).fetchone()
        if exists and not has_stats:
            conn.execute(f"ANALYZE {idx}")
    conn.commit()


def init_db(db_path: Path) -> list[str]:
    conn = connect(db_path)
    try:
        # Migrations run FIRST. schema.sql creates indexes over columns that
        # only exist on an upgraded database, and CREATE TABLE IF NOT EXISTS is
        # a no-op there - so running the script first would fail on "no such
        # column". On a fresh database migrate() finds no tables and does
        # nothing, then the script creates everything already complete.
        applied = migrate(conn)
        conn.executescript(SCHEMA.read_text())
        conn.commit()
        _analyze_new_indexes(conn)
        # Keyword search index (fts.py): instant on a new database, one full
        # read of postings on a store that predates it.
        from . import fts
        if fts.ensure(conn):
            applied.append("postings_fts")
        return applied
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Commit on clean exit, roll back on any exception. Runs must be
    idempotent, so a crashed sweep leaves the DB exactly as it started."""
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
