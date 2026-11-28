"""User accounts for the dashboard.

Password hashing mirrors tailorbird-web's scheme byte-for-byte (scrypt,
N=2**15, r=8, p=1, 16-byte random salt, base64 storage) so the two apps are
consistent about what a stored credential looks like and neither is the weak
one. That app's code is read-only reference here - nothing is imported from it,
because job-portal must keep its dependency graph empty.

Storage is job-portal's own `users` table. Small by design: this is a personal
tool, not a multi-tenant product.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3

from .util import utcnow

# Same scrypt parameters as tailorbird-web/app/accounts.py.
_N, _R, _P = 2 ** 15, 8, 1

# Burned on a login for an account that does not exist, so an unknown username
# costs the same ~100ms as a real one. Without it, "no such user" answers in
# about a millisecond and account enumeration becomes trivially measurable.
_DUMMY_SALT = b"job_portal-timing-equalizer"

_ADJECTIVES = (
    "amber brave calm clever coral crisp eager fair gentle golden happy ivory "
    "jolly keen lively lucky mellow noble olive proud quick quiet rapid royal "
    "sharp silver smooth solar sunny swift tidy true vivid warm wise zesty"
).split()
_NOUNS = (
    "anchor arrow badger beacon canyon cedar comet coral delta ember falcon "
    "forest garnet harbor heron island jasper kestrel lantern maple meadow "
    "onyx orbit otter pebble quartz raven ridge river sable summit thistle "
    "tiger topaz valley walnut willow"
).split()


def generate_password() -> str:
    """A readable passphrase for the CLI to print once to an operator's
    terminal (`user add` / `user passwd`). The word lists alone are only ~17
    bits, so a 4-hex-digit tail (another 16) is appended: enough that the
    printed value is not guessable, still short enough to relay by voice.

    NOT used for the web flows any more - those issue a one-time set-password
    link instead of ever handling a plaintext (see setup_tokens.py)."""
    return "{}-{}-{:02d}-{}".format(
        secrets.choice(_ADJECTIVES), secrets.choice(_NOUNS),
        secrets.randbelow(100), secrets.token_hex(2),
    )


def _hash(password: str, salt: bytes) -> str:
    raw = hashlib.scrypt(
        password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=64 * 1024 * 1024
    )
    return base64.b64encode(raw).decode()


def hash_password(password: str) -> tuple[str, str]:
    salt = secrets.token_bytes(16)
    return base64.b64encode(salt).decode(), _hash(password, salt)


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or secrets.token_hex(4)


# --- reads --------------------------------------------------------------

def get(conn: sqlite3.Connection, slug: str) -> dict | None:
    row = conn.execute("SELECT * FROM users WHERE slug = ?", (slug,)).fetchone()
    return _public(row) if row else None


def session_identity(conn: sqlite3.Connection, slug: str) -> dict | None:
    """The few fields a session needs, in one indexed lookup.

    The cookie carries identity; the database carries authority. Re-checking
    here on every request is what makes revoking admin - or deleting the
    account outright - take effect immediately, instead of only once the
    cookie happens to expire.
    """
    row = conn.execute(
        "SELECT slug, label, is_admin, auth_version, flockara_managed, flockara_sso_epoch "
        "FROM users WHERE slug = ?", (slug,)
    ).fetchone()
    if not row:
        return None
    return {"slug": row["slug"], "label": row["label"],
            "is_admin": bool(row["is_admin"]), "auth_version": row["auth_version"],
            "managed": bool(row["flockara_managed"]), "sso_epoch": row["flockara_sso_epoch"]}


def list_all(conn: sqlite3.Connection) -> list[dict]:
    return [_public(r) for r in conn.execute("SELECT * FROM users ORDER BY label")]


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def count_admins(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) c FROM users WHERE is_admin = 1").fetchone()["c"]


def admin_emails(conn: sqlite3.Connection) -> list[str]:
    """Every admin account's email, for notifying them about things that need
    review (a new self-serve signup request). Blank emails are skipped."""
    rows = conn.execute(
        "SELECT email FROM users WHERE is_admin = 1 AND TRIM(email) <> '' ORDER BY email"
    ).fetchall()
    return [r["email"].strip() for r in rows]


def _public(row) -> dict:
    return {
        "slug": row["slug"], "username": row["username"], "email": row["email"],
        "label": row["label"], "is_admin": bool(row["is_admin"]),
        "created_at": row["created_at"], "last_login_at": row["last_login_at"],
        "auth_version": row["auth_version"],
    }


# --- writes -------------------------------------------------------------

class AccountError(Exception):
    """A create/update that cannot be satisfied - message is user-facing."""


def _insert_user(
    conn: sqlite3.Connection, username: str, password: str,
    *, label: str | None, email: str, is_admin: bool,
) -> str:
    username = (username or "").strip()
    if not username:
        raise AccountError("A username is required.")
    if len(password) < 8:
        raise AccountError("Password must be at least 8 characters.")

    slug = slugify(username)
    if conn.execute(
        "SELECT 1 FROM users WHERE LOWER(username) = LOWER(?) OR slug = ?", (username, slug)
    ).fetchone():
        raise AccountError(f"An account named {username!r} already exists.")
    if email and conn.execute(
        "SELECT 1 FROM users WHERE flockara_managed = 0 AND email <> '' AND LOWER(email) = LOWER(?)", (email,)
    ).fetchone():
        raise AccountError(f"An account with the email {email!r} already exists.")

    salt_b64, hash_b64 = hash_password(password)
    conn.execute(
        """INSERT INTO users (slug, username, email, label, salt_b64, password_hash_b64,
                              is_admin, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (slug, username, (email or "").strip(), label or username, salt_b64, hash_b64,
         int(bool(is_admin)), utcnow()),
    )
    conn.commit()
    return slug


def create(
    conn: sqlite3.Connection,
    username: str,
    password: str | None = None,
    *,
    label: str | None = None,
    email: str = "",
    is_admin: bool = False,
) -> tuple[dict, str]:
    """Create a user with a known password. Returns (account, plaintext).

    The plaintext is returned once and never stored. Used by the CLI, which
    prints it to the operator's terminal. The web flows use create_pending()
    plus a setup link instead - a plaintext never goes into a URL or an email.
    """
    password = password or generate_password()
    slug = _insert_user(conn, username, password, label=label, email=email, is_admin=is_admin)
    return get(conn, slug), password


def create_pending(
    conn: sqlite3.Connection,
    username: str,
    *,
    label: str | None = None,
    email: str = "",
    is_admin: bool = False,
) -> dict:
    """Create a user with a random unusable password and no plaintext anywhere.
    The caller issues a one-time setup link (setup_tokens.issue) so the person
    chooses their own password. Returns the account only."""
    slug = _insert_user(
        conn, username, secrets.token_urlsafe(32),
        label=label, email=email, is_admin=is_admin,
    )
    return get(conn, slug)


def create_managed(conn: sqlite3.Connection, slug: str, *, email: str, label: str) -> dict:
    """The account behind a Flockara sign in that has no Job Portal login of its
    own. Random unusable password, marked managed so the legacy login lookup skips
    it. Idempotent: an existing managed row is returned as is."""
    row = conn.execute("SELECT flockara_managed FROM users WHERE slug = ?", (slug,)).fetchone()
    if row is not None:
        if not row["flockara_managed"]:
            raise AccountError("That account is not managed by Flockara.")
        return get(conn, slug)
    salt_b64, hash_b64 = hash_password(secrets.token_urlsafe(32))
    conn.execute(
        """INSERT INTO users (slug, username, email, label, salt_b64, password_hash_b64, is_admin,
                              created_at, flockara_managed)
           VALUES (?, ?, ?, ?, ?, ?, 0, ?, 1)""",
        (slug, slug, (email or "").strip(), (label or slug)[:80], salt_b64, hash_b64, utcnow()))
    conn.commit()
    return get(conn, slug)


def bump_sso_epoch(conn: sqlite3.Connection, slug: str) -> None:
    """End every Flockara minted session for this user; sessions from the
    legacy login are untouched."""
    conn.execute("UPDATE users SET flockara_sso_epoch = flockara_sso_epoch + 1 WHERE slug = ?", (slug,))
    conn.commit()


def delete_managed(conn: sqlite3.Connection, slug: str) -> bool:
    cur = conn.execute("DELETE FROM users WHERE slug = ? AND flockara_managed = 1 AND is_admin = 0", (slug,))
    conn.commit()
    return cur.rowcount > 0


def set_password(conn: sqlite3.Connection, slug: str, new_password: str) -> None:
    if len(new_password or "") < 8:
        raise AccountError("Password must be at least 8 characters.")
    salt_b64, hash_b64 = hash_password(new_password)
    conn.execute(
        "UPDATE users SET salt_b64 = ?, password_hash_b64 = ?, "
        "auth_version = auth_version + 1 WHERE slug = ?",
        (salt_b64, hash_b64, slug),
    )
    conn.commit()


def scramble_password(conn: sqlite3.Connection, slug: str) -> None:
    """Replace the stored credential with a random unusable one and bump
    auth_version. Used for an admin reset: the old password stops working and
    every existing session for that account is invalidated immediately, before
    the person has picked a new password via their reset link."""
    salt_b64, hash_b64 = hash_password(secrets.token_urlsafe(32))
    conn.execute(
        "UPDATE users SET salt_b64 = ?, password_hash_b64 = ?, "
        "auth_version = auth_version + 1 WHERE slug = ?",
        (salt_b64, hash_b64, slug),
    )
    conn.commit()


def delete(conn: sqlite3.Connection, slug: str) -> None:
    account = get(conn, slug)
    if account is None:
        raise AccountError("No such account.")
    if account["is_admin"] and count_admins(conn) <= 1:
        raise AccountError("That is the only admin account - promote another one first.")
    conn.execute("DELETE FROM users WHERE slug = ?", (slug,))
    conn.commit()


def note_login(conn: sqlite3.Connection, slug: str) -> None:
    conn.execute("UPDATE users SET last_login_at = ? WHERE slug = ?", (utcnow(), slug))
    conn.commit()


def update_profile(conn: sqlite3.Connection, slug: str, label: str, email: str) -> dict:
    """Self-service display-name / email edit. Username and password go through
    their own functions - this one never touches credentials."""
    label = (label or "").strip()
    email = (email or "").strip()
    if not label:
        raise AccountError("Display name can't be empty.")
    if email and conn.execute(
        "SELECT 1 FROM users WHERE slug <> ? AND flockara_managed = 0 AND email <> '' AND LOWER(email) = LOWER(?)",
        (slug, email),
    ).fetchone():
        raise AccountError(f"Another account already uses the email {email!r}.")
    conn.execute("UPDATE users SET label = ?, email = ? WHERE slug = ?", (label, email, slug))
    conn.commit()
    return get(conn, slug)


def set_admin(conn: sqlite3.Connection, slug: str, is_admin: bool) -> None:
    account = get(conn, slug)
    if account is None:
        raise AccountError("No such account.")
    if account["is_admin"] and not is_admin and count_admins(conn) <= 1:
        raise AccountError("That is the only admin account - promote another one first.")
    conn.execute("UPDATE users SET is_admin = ? WHERE slug = ?", (int(is_admin), slug))
    conn.commit()


def verify(conn: sqlite3.Connection, identifier: str, password: str) -> dict | None:
    """Return the account for this username-or-email/password pair, else None.

    Case-insensitive on the identifier (login fields should not be
    case-sensitive); the password itself stays case-sensitive.
    """
    if not identifier or not password:
        return None
    row = conn.execute(
        "SELECT slug, salt_b64, password_hash_b64 FROM users WHERE flockara_managed = 0 AND "
        "(LOWER(username) = LOWER(?) OR (email <> '' AND LOWER(email) = LOWER(?)))",
        (identifier, identifier),
    ).fetchone()
    if not row:
        _hash(password, _DUMMY_SALT)   # equalise timing, see _DUMMY_SALT
        return None
    salt = base64.b64decode(row["salt_b64"])
    if not hmac.compare_digest(_hash(password, salt), row["password_hash_b64"]):
        return None
    return get(conn, row["slug"])
