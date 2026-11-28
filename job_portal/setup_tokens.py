"""One-time links for setting a password.

Replaces the old flow that put a generated password in a redirect query string
and a plaintext email. Now an admin action (create account, approve request,
reset password) issues a token here; the person follows a link, the token is
consumed, and they choose their own password.

Only the SHA-256 of the token is stored - a leaked database row cannot be
turned back into a working link. Tokens are single-use (`used_at`) and
short-lived (`expires_at`, JOBPORTAL_SETUP_TOKEN_TTL_HOURS, default 48).
Issuing a new one for a user invalidates their earlier unused tokens of the
same purpose, so a resent link supersedes the first.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from .util import utcnow

PURPOSES = ("setup", "reset")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(conn: sqlite3.Connection, user_slug: str, purpose: str, ttl_hours: int) -> str:
    """Create a token for `user_slug` and return the raw value (the only time
    it exists in plaintext). Supersedes that user's earlier unused tokens of
    the same purpose."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r}")
    conn.execute(
        "UPDATE setup_tokens SET used_at = ? "
        "WHERE user_slug = ? AND purpose = ? AND used_at IS NULL",
        (utcnow(), user_slug, purpose),
    )
    token = secrets.token_urlsafe(32)
    expires = (
        datetime.now(timezone.utc) + timedelta(hours=max(1, ttl_hours))
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn.execute(
        "INSERT INTO setup_tokens (user_slug, token_hash, purpose, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_slug, _hash(token), purpose, utcnow(), expires),
    )
    conn.commit()
    return token


def peek(conn: sqlite3.Connection, token: str) -> dict | None:
    """Return {user_slug, purpose} if the token is currently valid, else None.
    Does not consume it - used to decide whether to render the form."""
    if not token:
        return None
    row = conn.execute(
        "SELECT user_slug, purpose, expires_at, used_at FROM setup_tokens WHERE token_hash = ?",
        (_hash(token),),
    ).fetchone()
    if row is None or row["used_at"] is not None:
        return None
    if row["expires_at"] <= utcnow():
        return None
    return {"user_slug": row["user_slug"], "purpose": row["purpose"]}


def consume(conn: sqlite3.Connection, token: str) -> dict | None:
    """Atomically mark the token used and return {user_slug, purpose}, or None
    if it was already used, expired, or unknown. The conditional UPDATE is what
    makes it single-use even under two near-simultaneous submits."""
    if not token:
        return None
    row = conn.execute(
        "SELECT id, user_slug, purpose, expires_at, used_at FROM setup_tokens "
        "WHERE token_hash = ?",
        (_hash(token),),
    ).fetchone()
    if row is None or row["used_at"] is not None or row["expires_at"] <= utcnow():
        return None
    cur = conn.execute(
        "UPDATE setup_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL",
        (utcnow(), row["id"]),
    )
    conn.commit()
    if cur.rowcount != 1:
        return None
    return {"user_slug": row["user_slug"], "purpose": row["purpose"]}


def purge_expired(conn: sqlite3.Connection, keep_days: int = 30) -> int:
    """Drop tokens that expired more than `keep_days` ago. Nothing depends on
    this running; it just keeps the table from growing forever."""
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=keep_days)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    cur = conn.execute("DELETE FROM setup_tokens WHERE expires_at < ?", (cutoff,))
    conn.commit()
    return cur.rowcount or 0
