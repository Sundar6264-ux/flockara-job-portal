"""All reads and writes against boards / postings / posting_revisions / runs.
Keeps SQL in one place so sync.py and discovery stay readable.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Iterable

from .connectors.base import BoardInfo
from .models import HASHED_FIELDS, JobPosting, normalize_hash_value
from .util import utcnow

# --- boards --------------------------------------------------------------


def upsert_board(
    conn: sqlite3.Connection, ats: str, token: str, info: BoardInfo, discovered_via: str
) -> int:
    now = utcnow()
    conn.execute(
        """INSERT INTO boards (ats, token, canonical_url, company_name, discovered_via,
                               job_count, first_verified_at, last_verified_at,
                               last_success_at, created_at)
           VALUES (:ats, :token, :url, :company, :via, :count, :now, :now, :now, :now)
           ON CONFLICT(ats, token) DO UPDATE SET
               canonical_url = excluded.canonical_url,
               company_name  = COALESCE(excluded.company_name, boards.company_name),
               -- A board that has been swept keeps the count its sweep saw.
               -- Discovery's count is only an estimate (iCIMS counts page 1
               -- only), and overwriting the swept count with it made the next
               -- sweep look short and flagged the board (2026-09-30).
               job_count     = CASE WHEN boards.last_observed_count IS NULL
                                    THEN excluded.job_count ELSE boards.job_count END,
               last_verified_at = excluded.last_verified_at,
               last_success_at  = excluded.last_success_at,
               consecutive_failures = 0,
               -- A verified board starts clean: a strike left from before
               -- must not let one later 404 retire it (2026-09-30).
               last_failure_kind = NULL,
               active = 1""",
        {
            "ats": ats,
            "token": token,
            "url": info.canonical_url,
            "company": info.company_name,
            "via": discovered_via,
            "count": info.job_count,
            "now": now,
        },
    )
    row = conn.execute(
        "SELECT id FROM boards WHERE ats = ? AND token = ?", (ats, token)
    ).fetchone()
    return int(row["id"])


def workday_canonical(conn: sqlite3.Connection) -> dict[str, str]:
    """lower(token) -> the token to keep, for Workday. Workday site names are
    case-insensitive (GoToCareers and gotocareers are one board), but Common
    Crawl finds both spellings, and each became its own board, swept twice and
    stored twice (81 pairs, ~38.7k duplicate postings on 2026-09-30). The oldest
    board of a spelling group is the one kept."""
    out: dict[str, str] = {}
    for r in conn.execute("SELECT token FROM boards WHERE ats = 'workday' ORDER BY id"):
        out.setdefault(r["token"].lower(), r["token"])
    return out


def retire_case_duplicates(conn: sqlite3.Connection) -> int:
    """Retire every Workday board that is another spelling of an older one, and
    close its open postings (the kept board lists the same ones). Idempotent."""
    keep = workday_canonical(conn)
    now = utcnow()
    retired = 0
    for r in conn.execute("SELECT id, token FROM boards WHERE ats = 'workday' AND active = 1").fetchall():
        canonical = keep.get(r["token"].lower())
        if canonical is None or canonical == r["token"]:
            continue
        conn.execute("UPDATE boards SET active = 0, sweep_status = 'duplicate', sweep_status_reason = ?,"
                     " sweep_status_at = ? WHERE id = ?", (f"same board as workday:{canonical}", now, r["id"]))
        conn.execute("UPDATE postings SET status = 'closed', closed_at = ? WHERE source_ats = 'workday'"
                     " AND board_token = ? AND status = 'open'", (now, r["token"]))
        retired += 1
    conn.commit()
    return retired


def iter_boards(conn: sqlite3.Connection, ats: str | None = None, active_only: bool = True):
    sql = "SELECT * FROM boards"
    clauses, params = [], []
    if active_only:
        clauses.append("active = 1")
    if ats:
        clauses.append("ats = ?")
        params.append(ats)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ats, token"
    return conn.execute(sql, params).fetchall()


def record_sweep_result(
    conn: sqlite3.Connection,
    board_id: int,
    ok: bool,
    job_count: int | None,
    deactivate_after: int,
) -> None:
    now = utcnow()
    if ok:
        conn.execute(
            """UPDATE boards SET last_verified_at = ?, last_success_at = ?,
                   consecutive_failures = 0, last_failure_kind = NULL,
                   job_count = COALESCE(?, job_count)
               WHERE id = ?""",
            (now, now, job_count, board_id),
        )
    else:
        conn.execute(
            """UPDATE boards
               SET last_verified_at = ?,
                   consecutive_failures = consecutive_failures + 1,
                   active = CASE WHEN consecutive_failures + 1 >= ? THEN 0 ELSE active END
               WHERE id = ?""",
            (now, deactivate_after, board_id),
        )


def record_board_failure_kind(conn: sqlite3.Connection, board_id: int, kind: str) -> None:
    """What kind of failure this sweep hit ('not_found' | 'other'), so the
    next sweep can tell "404 twice running" (see sync.py's confirmed-gone
    fast path) from "404 then something else" - only two of the SAME kind in
    a row counts as confirmation. record_sweep_result's ok=True branch clears
    this back to NULL."""
    conn.execute("UPDATE boards SET last_failure_kind = ? WHERE id = ?", (kind, board_id))


def record_sweep_health(
    conn: sqlite3.Connection,
    board_id: int,
    status: str | None,
    reason: str | None,
    observed_count: int,
) -> None:
    """Record how the last sweep of this board looked.

    `status` is 'suspect_partial' when the sweep returned far fewer postings
    than the board's trusted count and close_missing was held back, or None
    when the sweep was trusted (which also clears a previous suspect flag).
    `observed_count` is what the sweep actually saw either way - kept for
    diagnostics and to let the next sweep tell a stable smaller board from a
    board still glitching.
    """
    now = utcnow()
    conn.execute(
        """UPDATE boards
           SET sweep_status = ?, sweep_status_reason = ?,
               sweep_status_at = ?, last_observed_count = ?
           WHERE id = ?""",
        (status, reason, now, observed_count, board_id),
    )


# --- postings ----------------------------------------------------------

# Real bug (found 2026-09-16, live): `countries` was added to the schema,
# to JobPosting.row(), and to the one-time backfill_countries.py script when
# geo.py shipped (2026-09-07, e9e9aca) - but never added HERE, so every
# ongoing sync since that day silently dropped the computed country for
# every new/changed posting (row[c] for c in _POSTING_COLUMNS never
# included it). The one-time backfill gave the pre-existing corpus ~85%
# resolution; every posting synced afterward got NULL countries instead,
# invisible unless you filtered by country - a user on country=USA +
# posted-within-7-days saw the pool collapse from hundreds/day to single
# digits starting 2026-09-08, one sync cycle after the feature shipped.
# Fixed by adding it here; backfill_countries.py (safe to re-run) recovers
# the ~9 days of postings this silently affected.
_POSTING_COLUMNS = (
    "source_ats", "board_token", "external_id", "title", "company_name",
    "locations", "countries", "remote", "workplace_type", "team", "department",
    "employment_type", "description_html", "description_text", "compensation",
    "apply_url", "canonical_url", "posted_at", "updated_at", "raw_json",
    "comp_min", "comp_max", "comp_currency", "work_auth",
)


def upsert_posting(conn: sqlite3.Connection, posting: JobPosting) -> str:
    """Insert / update one posting.

    Returns 'new', 'changed', 'reopened' or 'unchanged'. 'reopened' is a
    posting that had been closed and is live again with identical content -
    real news, but not a content revision, so it writes no revision row."""
    row = posting.row()
    new_hash = posting.content_hash()
    new_fingerprint = posting.dedupe_fingerprint()
    now = utcnow()

    existing = conn.execute(
        """SELECT id, content_hash, status FROM postings
           WHERE source_ats = ? AND board_token = ? AND external_id = ?""",
        (posting.source_ats, posting.board_token, posting.external_id),
    ).fetchone()

    if existing is None:
        cols = ", ".join(_POSTING_COLUMNS) + ", content_hash, dedupe_fingerprint, first_seen_at, last_seen_at, status"
        placeholders = ", ".join(["?"] * (len(_POSTING_COLUMNS) + 5))
        conn.execute(
            f"INSERT INTO postings ({cols}) VALUES ({placeholders})",
            [row[c] for c in _POSTING_COLUMNS] + [new_hash, new_fingerprint, now, now, "open"],
        )
        return "new"

    if existing["content_hash"] == new_hash and existing["status"] == "open":
        conn.execute("UPDATE postings SET last_seen_at = ? WHERE id = ?", (now, existing["id"]))
        return "unchanged"

    content_changed = existing["content_hash"] != new_hash
    changed = _changed_fields(conn, existing["id"], posting) if content_changed else []
    set_clause = ", ".join(f"{c} = ?" for c in _POSTING_COLUMNS)
    conn.execute(
        f"""UPDATE postings SET {set_clause}, content_hash = ?, dedupe_fingerprint = ?, last_seen_at = ?,
                status = 'open', closed_at = NULL
            WHERE id = ?""",
        [row[c] for c in _POSTING_COLUMNS] + [new_hash, new_fingerprint, now, existing["id"]],
    )
    if content_changed:
        conn.execute(
            """INSERT INTO posting_revisions (posting_id, content_hash, changed_fields, observed_at)
               VALUES (?, ?, ?, ?)""",
            (existing["id"], new_hash, json.dumps(changed), now),
        )
        return "changed"
    return "reopened"


def _changed_fields(conn: sqlite3.Connection, posting_id: int, posting: JobPosting) -> list[str]:
    """Which hashed fields actually differ.

    Both sides are normalised the same way the hash is, so this can never come
    back empty for a posting whose hash changed - which it previously could,
    because it compared the raw stored JSON against the raw new value while the
    hash compared canonical forms.
    """
    prev = conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
    columns = prev.keys()
    new_payload = posting.hash_payload()
    return [
        name for name in HASHED_FIELDS
        if normalize_hash_value(name, prev[name] if name in columns else None)
        != new_payload[name]
    ]


def touch_seen(conn: sqlite3.Connection, source_ats: str, board_token: str, external_ids: Iterable[str]) -> None:
    """Record that this sweep saw these postings, including the ones it did not
    re-download (StillListed: unchanged, too old, or over the detail budget).
    Only upsert_posting used to set last_seen_at, so a posting listed every day
    but never re-fetched aged past retention_days and purge_stale deleted it
    while it was still open on the board (2026-09-30: 3,032 due in one purge,
    ~180k open postings stale on workday, smartrecruiters and icims)."""
    ids = list(dict.fromkeys(external_ids))
    now = utcnow()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        conn.execute(
            f"UPDATE postings SET last_seen_at = ? WHERE source_ats = ? AND board_token = ?"
            f" AND external_id IN ({','.join('?' * len(chunk))})",
            (now, source_ats, board_token, *chunk),
        )


def close_missing(
    conn: sqlite3.Connection, source_ats: str, board_token: str, seen_ids: Iterable[str]
) -> int:
    """Mark every open posting on this board that wasn't seen this sweep as
    closed. Only call after a *successful* full listing - a failed fetch must
    never look like a board full of closed jobs."""
    seen = set(seen_ids)
    now = utcnow()
    rows = conn.execute(
        """SELECT id, external_id FROM postings
           WHERE source_ats = ? AND board_token = ? AND status = 'open'""",
        (source_ats, board_token),
    ).fetchall()
    closed = 0
    for r in rows:
        if r["external_id"] not in seen:
            conn.execute(
                "UPDATE postings SET status = 'closed', closed_at = ? WHERE id = ?",
                (now, r["id"]),
            )
            closed += 1
    return closed


# --- runs --------------------------------------------------------------


def start_run(conn: sqlite3.Connection, kind: str, params: dict) -> int:
    cur = conn.execute(
        "INSERT INTO runs (kind, started_at, notes) VALUES (?, ?, ?)",
        (kind, utcnow(), json.dumps({"params": params, "errors": []})),
    )
    conn.commit()
    return int(cur.lastrowid)


MAX_LOGGED_ERRORS = 200


def finish_run(conn: sqlite3.Connection, run_id: int, ok: bool, stats: dict, errors: list) -> None:
    row = conn.execute("SELECT notes FROM runs WHERE id = ?", (run_id,)).fetchone()
    parsed = json.loads(row["notes"]) if row and row["notes"] else {}
    # A wide discovery run can produce tens of thousands of errors; storing them
    # all would make this one row larger than the data it describes.
    parsed["errors"] = errors[:MAX_LOGGED_ERRORS]
    if len(errors) > MAX_LOGGED_ERRORS:
        parsed["errors_truncated"] = len(errors) - MAX_LOGGED_ERRORS
    # Snapshot the open-posting total at every run finish, sync or discover, so
    # health.py has a rolling baseline to spot a sharp drop against without a
    # dedicated metrics table. One COUNT per run is nothing next to the sweep.
    open_now = conn.execute(
        "SELECT COUNT(*) c FROM postings WHERE status = 'open'"
    ).fetchone()["c"]
    conn.execute(
        """UPDATE runs SET finished_at = ?, ok = ?, boards_total = ?, boards_ok = ?,
               boards_failed = ?, postings_seen = ?, postings_new = ?,
               postings_changed = ?, postings_closed = ?, postings_open = ?, notes = ?
           WHERE id = ?""",
        (
            utcnow(),
            int(ok),
            stats.get("boards_total", 0),
            stats.get("boards_ok", 0),
            stats.get("boards_failed", 0),
            stats.get("postings_seen", 0),
            stats.get("postings_new", 0),
            stats.get("postings_changed", 0),
            stats.get("postings_closed", 0),
            open_now,
            json.dumps(parsed),
            run_id,
        ),
    )
    conn.commit()


# --- retention ---------------------------------------------------------


def _cutoff(days: int) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(days=days))
        .replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def purge_stale(
    conn: sqlite3.Connection, retention_days: int, max_posting_age_days: int = 0
) -> dict:
    """Drop postings on two independent clocks.

    **Not seen recently** (`last_seen_at` older than `retention_days`): the
    board stopped listing it, so it is gone. This clock deliberately is not
    `posted_at` - a posting we keep finding every day is live no matter when it
    was first published.

    **Published too long ago** (`posted_at` older than `max_posting_age_days`):
    a board still advertising a role first published years ago is showing an
    evergreen or abandoned req, not a live opening. These are also skipped at
    ingest; this clause clears out any stored before the cap existed.

    A posting with no `posted_at` is never dropped by the second clock - unknown
    is not the same as ancient.
    """
    if retention_days <= 0 and max_posting_age_days <= 0:
        return {"deleted": 0, "revisions_deleted": 0, "cutoff": None,
                "deleted_stale": 0, "deleted_too_old": 0}

    doomed: set[int] = set()
    stale_count = old_count = 0
    cutoff = None
    if retention_days > 0:
        cutoff = _cutoff(retention_days)
        stale = {r["id"] for r in conn.execute(
            "SELECT id FROM postings WHERE last_seen_at < ?", (cutoff,))}
        stale_count = len(stale)
        doomed |= stale
    if max_posting_age_days > 0:
        age_cutoff = _cutoff(max_posting_age_days)
        old = {r["id"] for r in conn.execute(
            "SELECT id FROM postings WHERE posted_at IS NOT NULL AND posted_at < ?",
            (age_cutoff,))}
        old_count = len(old - doomed)
        doomed |= old
    doomed = list(doomed)
    revisions = 0
    # SQLite caps host parameters (999 by default on older builds), and a first
    # purge after raising the cap can doom thousands of rows - so delete in
    # chunks rather than one enormous IN list.
    for start in range(0, len(doomed), 500):
        chunk = doomed[start:start + 500]
        marks = ",".join("?" * len(chunk))
        # ON DELETE CASCADE covers posting_revisions, but count them first so
        # the run report is honest about what left the database.
        revisions += conn.execute(
            f"SELECT COUNT(*) c FROM posting_revisions WHERE posting_id IN ({marks})", chunk
        ).fetchone()["c"]
        conn.execute(f"DELETE FROM postings WHERE id IN ({marks})", chunk)
    return {
        "deleted": len(doomed),
        "deleted_stale": stale_count,
        "deleted_too_old": old_count,
        "revisions_deleted": revisions,
        "cutoff": cutoff,
    }


def purge_http_cache(conn: sqlite3.Connection, retention_days: int) -> int:
    """Drop conditional-request cache entries older than the window. They only
    ever save one re-fetch, so keeping them past the data they describe is
    pure weight."""
    if retention_days <= 0:
        return 0
    cur = conn.execute("DELETE FROM http_cache WHERE fetched_at < ?", (_cutoff(retention_days),))
    return cur.rowcount or 0
