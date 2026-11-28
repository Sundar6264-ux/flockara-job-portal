"""Every SQL statement this package runs, and the DDL for its own tables.

All of it is additive. The tables are namespaced `fit_*` and created here by
`init_schema()` (idempotent, safe on every call) rather than in the project's
`schema.sql` or `db._ADDED_COLUMNS`, so no pre-existing file changes. Nothing
here ever writes to `postings`, `boards`, `runs`, `users`, `downloads`, or any
other existing table - `postings` is read, never touched.

Tables
------
fit_index_meta          key/value: last index build time, source counts
fit_posting_snapshot    per-posting metadata only (title, company, hash,
                        links) - NOT the description text, to keep the file
                        growth to the FTS index alone. Refreshed from
                        `postings` by `index.refresh`; `postings` is only read.
fit_posting_fts         a standalone FTS5 table. It holds the one copy of the
                        searchable text (title/company/description); the worker
                        reads a posting's description back from here at assess
                        time. No triggers - `index.refresh` writes it directly.
fit_operations          durable queue + result store, one row per assessment
fit_assessment_cache    (resume_version, posting_hash, assessor, versions) ->
                        a finished result, so a repeat never recomputes
fit_clarification_answers   candidate answers, timestamped, never overwriting
                        the original resume
fit_ai_enrichment       display copy of Flockara's AI review per (user, posting,
                        resume version, posting hash); see bridge.py
"""

from __future__ import annotations

import json
import sqlite3

from ..health import SYNC_FULL_SWEEP_MIN_BOARDS
from ..util import utcnow
from .textutil import sha256_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS fit_index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fit_posting_snapshot (
    posting_id       INTEGER PRIMARY KEY,   -- == postings.id, but not a FK: this table
                                            -- must survive independently of postings churn
    content_hash     TEXT NOT NULL,         -- copied from postings.content_hash at refresh
    title            TEXT NOT NULL,
    company_name     TEXT,
    locations        TEXT,
    workplace_type   TEXT,
    employment_type  TEXT,
    apply_url        TEXT,
    canonical_url    TEXT,
    posted_at        TEXT,
    source_ats       TEXT,
    indexed_at       TEXT NOT NULL
);

-- Standalone FTS5 (no content= table): this holds the single copy of the
-- searchable text. rowid is the posting id. Written directly by index.refresh
-- and fixtures.seed - no triggers, so nothing here can fire off a write to
-- `postings` or anything else.
CREATE VIRTUAL TABLE IF NOT EXISTS fit_posting_fts USING fts5(
    title, company_name, description_text,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS fit_operations (
    id                   INTEGER PRIMARY KEY,
    owner_slug           TEXT NOT NULL,
    resume_version       TEXT NOT NULL,
    resume_text          TEXT NOT NULL,      -- exact text assessed (incl. folded answers)
    resume_addendum      TEXT NOT NULL DEFAULT '',  -- just the clarifications, for display
    posting_id           INTEGER NOT NULL,
    posting_content_hash TEXT NOT NULL,
    posting_title        TEXT NOT NULL DEFAULT '',
    posting_company      TEXT,
    assessor             TEXT NOT NULL DEFAULT 'rule',
    policy_version       TEXT NOT NULL,
    schema_version       TEXT NOT NULL,
    rule_version         TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT 'queued',
    verdict              TEXT,
    rationale            TEXT,
    result_json          TEXT,
    error                TEXT,
    parent_id            INTEGER,
    created_at           TEXT NOT NULL,
    started_at           TEXT,
    finished_at          TEXT,
    attempts             INTEGER NOT NULL DEFAULT 0,
    worker               TEXT
);
CREATE INDEX IF NOT EXISTS idx_fit_ops_owner  ON fit_operations(owner_slug, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_fit_ops_status ON fit_operations(status, id);
CREATE INDEX IF NOT EXISTS idx_fit_ops_post   ON fit_operations(posting_id);

CREATE TABLE IF NOT EXISTS fit_assessment_cache (
    cache_key   TEXT PRIMARY KEY,
    verdict     TEXT NOT NULL,
    rationale   TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fit_clarification_answers (
    id           INTEGER PRIMARY KEY,
    owner_slug   TEXT NOT NULL,
    operation_id INTEGER NOT NULL,
    question     TEXT NOT NULL,
    answer       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fit_answers_op ON fit_clarification_answers(operation_id);

-- The person's latest Flockara verification state (ready, key_locked,
-- daily_cap_reached, globally_capped, provider_unavailable, disabled, degraded,
-- not_linked), as Flockara last reported it, for the banner above results.
CREATE TABLE IF NOT EXISTS fit_account_state (
    user_slug  TEXT PRIMARY KEY,
    state      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- AI review results for display, pushed back by Flockara (Tailorbird owns the
-- AI assessment and its cache; this is a read copy for Job Portal's own pages,
-- see bridge.py). One row per (user, posting, resume text, posting text).
CREATE TABLE IF NOT EXISTS fit_ai_enrichment (
    user_slug       TEXT NOT NULL,
    posting_id      INTEGER NOT NULL,
    resume_version  TEXT NOT NULL,
    job_hash        TEXT NOT NULL,
    status          TEXT NOT NULL,      -- pending | completed | failed | ineligible | off
    reason          TEXT,
    payload_json    TEXT,               -- canonical fit including its `ai` block, once completed
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (user_slug, posting_id, resume_version, job_hash)
);
"""

MAX_ATTEMPTS = 3


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


# --- index meta / snapshot ------------------------------------------------

def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM fit_index_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO fit_index_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def snapshot_hashes(conn: sqlite3.Connection) -> dict[int, str]:
    return {r["posting_id"]: r["content_hash"]
            for r in conn.execute("SELECT posting_id, content_hash FROM fit_posting_snapshot")}


def snapshot_upsert(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """INSERT INTO fit_posting_snapshot(
               posting_id, content_hash, title, company_name, locations,
               workplace_type, employment_type, apply_url, canonical_url, posted_at,
               source_ats, indexed_at)
           VALUES (:posting_id, :content_hash, :title, :company_name, :locations,
                   :workplace_type, :employment_type, :apply_url, :canonical_url, :posted_at,
                   :source_ats, :indexed_at)
           ON CONFLICT(posting_id) DO UPDATE SET
               content_hash=excluded.content_hash, title=excluded.title,
               company_name=excluded.company_name,
               locations=excluded.locations, workplace_type=excluded.workplace_type,
               employment_type=excluded.employment_type, apply_url=excluded.apply_url,
               canonical_url=excluded.canonical_url, posted_at=excluded.posted_at,
               source_ats=excluded.source_ats, indexed_at=excluded.indexed_at""",
        row,
    )


def fts_upsert(conn: sqlite3.Connection, posting_id: int, title: str,
               company_name: str | None, description_text: str) -> None:
    conn.execute("DELETE FROM fit_posting_fts WHERE rowid = ?", (posting_id,))
    conn.execute(
        "INSERT INTO fit_posting_fts(rowid, title, company_name, description_text) VALUES (?, ?, ?, ?)",
        (posting_id, title or "", company_name or "", description_text or ""),
    )


def snapshot_delete(conn: sqlite3.Connection, posting_ids: list[int]) -> None:
    if not posting_ids:
        return
    marks = ",".join("?" for _ in posting_ids)
    conn.execute(f"DELETE FROM fit_posting_snapshot WHERE posting_id IN ({marks})", tuple(posting_ids))
    conn.execute(f"DELETE FROM fit_posting_fts WHERE rowid IN ({marks})", tuple(posting_ids))


def snapshot_get(conn: sqlite3.Connection, posting_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM fit_posting_snapshot WHERE posting_id = ?", (posting_id,)
    ).fetchone()


def description_for(conn: sqlite3.Connection, posting_id: int) -> str | None:
    row = conn.execute(
        "SELECT description_text FROM fit_posting_fts WHERE rowid = ?", (posting_id,)
    ).fetchone()
    return row["description_text"] if row else None


def index_status(conn: sqlite3.Connection) -> dict:
    count = conn.execute("SELECT COUNT(*) c FROM fit_posting_snapshot").fetchone()["c"]
    return {
        "count": count,
        "last_build": meta_get(conn, "last_build"),
        "last_source_open": meta_get(conn, "last_source_open"),
    }


def sync_completed_since(conn: sqlite3.Connection, last_build_iso: str | None) -> bool:
    """True when a full Job Portal `sync` sweep has finished since the fit
    index was last built (or the index has never been built and a sweep
    exists). This is the only automatic trigger for a refresh - the worker
    never builds on startup or on a wall-clock timer.

    Reads the `runs` table only; it does not write it or `postings`.

    Real bug (found 2026-09-16, live): this used to require `ok = 1` (zero
    board failures across the whole sweep) - the same bar health.py's
    `_check_sync` used to require, and just as unachievable at ~3,340
    boards hitting real external ATS endpoints (a handful of permanently
    dead boards is normal, ongoing background churn, not a sign anything
    is wrong). Because no `ok = 1` sweep had finished since 2026-09-07 -
    the day the country-dropdown feature shipped, coincidentally the same
    day the `_POSTING_COLUMNS` bug started - this trigger was permanently
    False for 9 days. The index never auto-refreshed despite sync running
    daily: confirmed against the live database, 36,406 currently-open
    postings (roughly half the open corpus) were never indexed, and 4,759
    indexed snapshot rows pointed at postings that had since closed.
    `boards_total >= SYNC_FULL_SWEEP_MIN_BOARDS` (same constant health.py
    uses) still excludes a targeted single-board debug run from counting
    as a real sweep.
    """
    row = conn.execute(
        "SELECT finished_at FROM runs WHERE kind = 'sync' "
        "AND finished_at IS NOT NULL AND boards_total >= ? ORDER BY id DESC LIMIT 1",
        (SYNC_FULL_SWEEP_MIN_BOARDS,),
    ).fetchone()
    if row is None:
        return False
    if not last_build_iso:
        return True
    return str(row["finished_at"]) > str(last_build_iso)


# --- operations ---------------------------------------------------------

_OP_COLS = (
    "owner_slug, resume_version, resume_text, resume_addendum, posting_id, "
    "posting_content_hash, posting_title, posting_company, assessor, policy_version, "
    "schema_version, rule_version, status, parent_id, created_at, attempts"
)


def enqueue_operation(conn: sqlite3.Connection, *, owner_slug: str, resume_version: str,
                      resume_text: str, resume_addendum: str, posting_id: int,
                      posting_content_hash: str, posting_title: str, posting_company: str | None,
                      assessor: str, policy_version: str, schema_version: str, rule_version: str,
                      parent_id: int | None = None) -> int:
    cur = conn.execute(
        f"INSERT INTO fit_operations ({_OP_COLS}) VALUES "
        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, 0)",
        (owner_slug, resume_version, resume_text, resume_addendum, posting_id,
         posting_content_hash, posting_title, posting_company, assessor, policy_version,
         schema_version, rule_version, parent_id, utcnow()),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_operation(conn: sqlite3.Connection, op_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM fit_operations WHERE id = ?", (op_id,)).fetchone()


def list_operations(conn: sqlite3.Connection, owner_slug: str, limit: int = 40) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM fit_operations WHERE owner_slug = ? ORDER BY id DESC LIMIT ?",
        (owner_slug, limit),
    ).fetchall()


def find_active_operation(conn: sqlite3.Connection, owner_slug: str, resume_version: str,
                          posting_id: int) -> sqlite3.Row | None:
    """An existing queued/assessing/completed op for the exact same triple, so a
    double-click or a page refresh reuses it instead of paying for it again."""
    return conn.execute(
        "SELECT * FROM fit_operations WHERE owner_slug = ? AND resume_version = ? "
        "AND posting_id = ? AND status IN ('queued', 'assessing', 'completed') "
        "ORDER BY id DESC LIMIT 1",
        (owner_slug, resume_version, posting_id),
    ).fetchone()


def claim_next(conn: sqlite3.Connection, worker: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT id, attempts FROM fit_operations WHERE status = 'queued' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    if row["attempts"] >= MAX_ATTEMPTS:
        conn.execute(
            "UPDATE fit_operations SET status='failed', error=?, finished_at=? WHERE id=? AND status='queued'",
            (f"gave up after {row['attempts']} attempts", utcnow(), row["id"]),
        )
        conn.commit()
        return None
    cur = conn.execute(
        "UPDATE fit_operations SET status='assessing', started_at=?, attempts=attempts+1, worker=? "
        "WHERE id=? AND status='queued'",
        (utcnow(), worker, row["id"]),
    )
    conn.commit()
    if cur.rowcount != 1:
        return None
    return get_operation(conn, row["id"])


def complete_operation(conn: sqlite3.Connection, op_id: int, verdict: str, rationale: str,
                       result_payload: dict) -> None:
    conn.execute(
        "UPDATE fit_operations SET status='completed', verdict=?, rationale=?, result_json=?, "
        "error=NULL, finished_at=? WHERE id=? AND status='assessing'",
        (verdict, rationale, json.dumps(result_payload, ensure_ascii=False), utcnow(), op_id),
    )
    conn.commit()


def fail_operation(conn: sqlite3.Connection, op_id: int, error: str, *, requeue: bool) -> None:
    """A failure is always a technical error, never a verdict. `requeue` puts it
    back for another attempt (claim_next enforces MAX_ATTEMPTS)."""
    status = "queued" if requeue else "failed"
    finished = None if requeue else utcnow()
    conn.execute(
        "UPDATE fit_operations SET status=?, error=?, finished_at=? WHERE id=? AND status='assessing'",
        (status, error[:2000], finished, op_id),
    )
    conn.commit()


def mark_stale_for_resume_change(conn: sqlite3.Connection, owner_slug: str, current_version: str) -> int:
    """Any of this owner's finished-or-waiting operations for a *different*
    resume version are now stale: the thing they were about has changed."""
    cur = conn.execute(
        "UPDATE fit_operations SET status='stale', finished_at=COALESCE(finished_at, ?) "
        "WHERE owner_slug=? AND resume_version<>? AND status IN ('completed', 'queued')",
        (utcnow(), owner_slug, current_version),
    )
    conn.commit()
    return cur.rowcount


def mark_stale_for_posting(conn: sqlite3.Connection, posting_id: int, new_hash: str) -> int:
    cur = conn.execute(
        "UPDATE fit_operations SET status='stale', finished_at=COALESCE(finished_at, ?) "
        "WHERE posting_id=? AND posting_content_hash<>? AND status IN ('completed', 'queued')",
        (utcnow(), posting_id, new_hash),
    )
    conn.commit()
    return cur.rowcount


def reset_stuck_assessing(conn: sqlite3.Connection) -> int:
    """On worker start, anything left 'assessing' by a previous process crash
    goes back in the queue (attempts already counted, so MAX_ATTEMPTS still
    bounds it)."""
    cur = conn.execute("UPDATE fit_operations SET status='queued', worker=NULL WHERE status='assessing'")
    conn.commit()
    return cur.rowcount


# --- assessment cache -------------------------------------------------

def cache_key(resume_version: str, posting_hash: str, assessor: str,
              policy_version: str, schema_version: str, rule_version: str) -> str:
    return sha256_text("|".join((resume_version, posting_hash, assessor,
                                 policy_version, schema_version, rule_version)))


def cache_get(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute(
        "SELECT verdict, rationale, result_json FROM fit_assessment_cache WHERE cache_key = ?",
        (key,),
    ).fetchone()
    if not row:
        return None
    return {"verdict": row["verdict"], "rationale": row["rationale"],
            "result": json.loads(row["result_json"])}


def cache_put(conn: sqlite3.Connection, key: str, verdict: str, rationale: str, result_payload: dict) -> None:
    conn.execute(
        "INSERT INTO fit_assessment_cache(cache_key, verdict, rationale, result_json, created_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(cache_key) DO NOTHING",
        (key, verdict, rationale, json.dumps(result_payload, ensure_ascii=False), utcnow()),
    )
    conn.commit()


def cache_prune(conn: sqlite3.Connection, keep_days: int) -> int:
    cur = conn.execute(
        "DELETE FROM fit_assessment_cache WHERE created_at < datetime('now', ?)",
        (f"-{int(keep_days)} days",),
    )
    conn.commit()
    return cur.rowcount


# --- clarification answers ------------------------------------------

def add_answers(conn: sqlite3.Connection, owner_slug: str, operation_id: int,
                qa_pairs: list[tuple[str, str]]) -> None:
    now = utcnow()
    conn.executemany(
        "INSERT INTO fit_clarification_answers(owner_slug, operation_id, question, answer, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(owner_slug, operation_id, q, a, now) for q, a in qa_pairs if a.strip()],
    )
    conn.commit()


def answers_for(conn: sqlite3.Connection, operation_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT question, answer, created_at FROM fit_clarification_answers "
        "WHERE operation_id = ? ORDER BY id",
        (operation_id,),
    ).fetchall()
