"""Per-user "already downloaded" marks - see schema.sql's comment on the
`downloads` table for what this is and, just as importantly, what it isn't
(not an application tracker; that's tracked elsewhere).
"""

from __future__ import annotations

import sqlite3

from .util import utcnow


def mark(conn: sqlite3.Connection, user_slug: str, posting_ids: list[int]) -> None:
    """Record that `user_slug` has downloaded each posting, now. Safe to call
    with ids already marked - the unique constraint just leaves them alone."""
    now = utcnow()
    conn.executemany(
        "INSERT INTO downloads (user_slug, posting_id, downloaded_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_slug, posting_id) DO NOTHING",
        [(user_slug, pid, now) for pid in posting_ids],
    )
    conn.commit()


def unmark(conn: sqlite3.Connection, user_slug: str, posting_id: int) -> None:
    conn.execute(
        "DELETE FROM downloads WHERE user_slug = ? AND posting_id = ?", (user_slug, posting_id)
    )
    conn.commit()


def toggle(conn: sqlite3.Connection, user_slug: str, posting_id: int) -> bool:
    """Flip the mark for one posting. Returns the new state (True = downloaded)."""
    existing = conn.execute(
        "SELECT 1 FROM downloads WHERE user_slug = ? AND posting_id = ?", (user_slug, posting_id)
    ).fetchone()
    if existing:
        unmark(conn, user_slug, posting_id)
        return False
    mark(conn, user_slug, [posting_id])
    return True


def downloaded_ids(conn: sqlite3.Connection, user_slug: str, posting_ids: list[int]) -> set[int]:
    """Which of these ids does `user_slug` already have marked? Used to badge a
    result page without a query per row."""
    if not posting_ids:
        return set()
    marks: set[int] = set()
    for start in range(0, len(posting_ids), 500):
        chunk = posting_ids[start:start + 500]
        marks_sql = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT posting_id FROM downloads WHERE user_slug = ? AND posting_id IN ({marks_sql})",
            [user_slug, *chunk],
        )
        marks.update(r["posting_id"] for r in rows)
    return marks


def list_for_user(conn: sqlite3.Connection, user_slug: str, limit: int = 500) -> list[sqlite3.Row]:
    """This user's downloaded jobs, most recently downloaded first. Postings
    that have since been purged from the store are silently excluded - the
    JOIN just drops them, which is the right behaviour: nothing to show for a
    job that no longer exists."""
    return conn.execute(
        """SELECT p.*, d.downloaded_at
           FROM downloads d JOIN postings p ON p.id = d.posting_id
           WHERE d.user_slug = ?
           ORDER BY d.downloaded_at DESC
           LIMIT ?""",
        (user_slug, limit),
    ).fetchall()
