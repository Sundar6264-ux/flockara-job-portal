"""Full text index over postings for keyword search (added 2026-09-21).

`postings_fts` is an FTS5 table in external content mode: it stores only the
index, reading title, company and description from `postings` itself, so the
text is not stored twice. Three triggers keep it in step with every insert,
content update and delete (sync, purge, maintenance). The update trigger fires
only when one of the indexed columns changes, so the `last_seen_at` touch that
every unchanged posting gets on each sync costs nothing.

It is deliberately not in schema.sql: with external content, a trigger that
deletes a row the index never held corrupts the index. So the table, its
triggers and the initial build are created together, in one transaction, by
ensure(). On a new database that is instant; on an existing store it reads every
posting once (about two minutes for 80,000).

Tokenizer: unicode61 with '+' and '#' kept inside tokens, so C++ and C# are
words. No stemming: the Porter stemmer reduces "internal" and "international"
to "intern", which is exactly the confusion this index exists to remove; word
endings are expanded explicitly in textmatch.fts_query instead.
"""

from __future__ import annotations

import logging
import sqlite3
import time

_log = logging.getLogger("job_portal.fts")

_DDL = """
CREATE VIRTUAL TABLE postings_fts USING fts5(
    title, company_name, description_text,
    content='postings', content_rowid='id',
    tokenize="unicode61 remove_diacritics 2 tokenchars '+#'"
);
CREATE TRIGGER postings_fts_ai AFTER INSERT ON postings BEGIN
    INSERT INTO postings_fts(rowid, title, company_name, description_text)
    VALUES (new.id, new.title, new.company_name, new.description_text);
END;
CREATE TRIGGER postings_fts_ad AFTER DELETE ON postings BEGIN
    INSERT INTO postings_fts(postings_fts, rowid, title, company_name, description_text)
    VALUES ('delete', old.id, old.title, old.company_name, old.description_text);
END;
CREATE TRIGGER postings_fts_au AFTER UPDATE OF title, company_name, description_text ON postings BEGIN
    INSERT INTO postings_fts(postings_fts, rowid, title, company_name, description_text)
    VALUES ('delete', old.id, old.title, old.company_name, old.description_text);
    INSERT INTO postings_fts(rowid, title, company_name, description_text)
    VALUES (new.id, new.title, new.company_name, new.description_text);
END;
"""

_available: tuple[float, bool] | None = None


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'postings_fts'").fetchone() is not None


def ensure(conn: sqlite3.Connection) -> bool:
    """Create and build the index if it is missing. Returns True if it built."""
    if exists(conn):
        return False
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'postings'").fetchone() is None:
        return False
    started = time.time()
    conn.commit()
    try:
        # One transaction for table, triggers and build: no moment exists where
        # a trigger could touch an index that has not been built yet.
        conn.executescript("BEGIN IMMEDIATE;\n" + _DDL
                           + "\nINSERT INTO postings_fts(postings_fts) VALUES ('rebuild');\nCOMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    global _available
    _available = None
    _log.info("postings_fts built in %.0fs", time.time() - started)
    return True


def rebuild(conn: sqlite3.Connection) -> None:
    """Rebuild from postings; the repair if the index is ever suspected wrong."""
    conn.execute("INSERT INTO postings_fts(postings_fts) VALUES ('rebuild')")
    conn.commit()


def available(conn: sqlite3.Connection) -> bool:
    """Cached for a minute so search does not ask sqlite_master every time."""
    global _available
    now = time.time()
    if _available is None or now - _available[0] > 60:
        _available = (now, exists(conn))
    return _available[1]
