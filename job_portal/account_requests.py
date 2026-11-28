"""Self-serve signup requests, pending admin approval.

A request never becomes a live account by itself - `approve()` is the only
function that inserts into `users` (via `accounts.create_pending`), same
two-step shape as tailorbird-web's own account_requests.py. Kept deliberately
small: no resume attachment, no username chosen by the requester. The account
is created with no usable password; the person sets one through a one-time
link (`setup_tokens`), so no plaintext is ever generated or emailed.
"""

from __future__ import annotations

import sqlite3

from . import accounts
from .util import utcnow


class AccountRequestError(Exception):
    """A create/approve/reject that cannot be satisfied - message is user-facing."""


def identifier_taken(conn: sqlite3.Connection, username: str, email: str) -> bool:
    """True if a live account OR a pending request already uses this username
    or email - checked together so a second request can't queue up behind one
    that would fail at approval anyway."""
    if conn.execute(
        "SELECT 1 FROM users WHERE LOWER(username) = LOWER(?) "
        "OR (flockara_managed = 0 AND email <> '' AND LOWER(email) = LOWER(?))",
        (username, email),
    ).fetchone():
        return True
    return bool(conn.execute(
        "SELECT 1 FROM account_requests WHERE status = 'pending' "
        "AND (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?))",
        (username, email),
    ).fetchone())


def create(conn: sqlite3.Connection, username: str, email: str, label: str, note: str) -> dict:
    username = (username or "").strip()
    email = (email or "").strip()
    label = (label or "").strip() or username
    note = (note or "").strip()
    if not username:
        raise AccountRequestError("A username is required.")
    if not email:
        raise AccountRequestError("An email address is required.")
    if identifier_taken(conn, username, email):
        raise AccountRequestError(
            "That username or email is already in use or already has a pending request."
        )
    cur = conn.execute(
        """INSERT INTO account_requests (username, email, label, note, status, created_at)
           VALUES (?, ?, ?, ?, 'pending', ?)""",
        (username, email, label, note, utcnow()),
    )
    conn.commit()
    return get(conn, cur.lastrowid)


def get(conn: sqlite3.Connection, request_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM account_requests WHERE id = ?", (request_id,)).fetchone()
    return dict(row) if row else None


def list_pending(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(r) for r in conn.execute(
            "SELECT * FROM account_requests WHERE status = 'pending' ORDER BY created_at"
        )
    ]


def count_pending(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM account_requests WHERE status = 'pending'"
    ).fetchone()["c"]


def approve(conn: sqlite3.Connection, request_id: int, reviewer_slug: str) -> dict:
    """Create the live account (with no usable password) and mark the request
    approved. The caller issues a one-time setup link so the person picks their
    own password - no plaintext is generated, shown, or emailed. Returns the
    account."""
    req = get(conn, request_id)
    if req is None or req["status"] != "pending":
        raise AccountRequestError("No such pending request.")
    account = accounts.create_pending(
        conn, req["username"], label=req["label"], email=req["email"],
    )
    conn.execute(
        "UPDATE account_requests SET status = 'approved', reviewed_at = ?, reviewed_by = ? "
        "WHERE id = ?",
        (utcnow(), reviewer_slug, request_id),
    )
    conn.commit()
    return account


def reject(conn: sqlite3.Connection, request_id: int, reviewer_slug: str) -> dict:
    req = get(conn, request_id)
    if req is None or req["status"] != "pending":
        raise AccountRequestError("No such pending request.")
    conn.execute(
        "UPDATE account_requests SET status = 'rejected', reviewed_at = ?, reviewed_by = ? "
        "WHERE id = ?",
        (utcnow(), reviewer_slug, request_id),
    )
    conn.commit()
    return req
