"""Flockara unified identity, Job Portal side. No web imports: this module is
the logic, flockara_web.py is the routes.

Two roles, both OAuth 2.0 Authorization Code with PKCE (S256):

* Client of flockara.com for "Continue with Flockara". Job Portal sends the
  browser to flockara.com/oauth/authorize, gets back a 60 second single use code,
  redeems it server to server with a client secret and the PKCE verifier, and
  mints its own session for the mapped Job Portal account.
* Authorization server for one purpose only: proving that a browser just typed
  the password of a Job Portal account, so Flockara can link it to an identity.

Everything is inert until FLOCKARA_SHARED_SECRET is set and the
`unified_identity` flag is on. The legacy login never depends on any of this.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_TS = "%Y-%m-%dT%H:%M:%SZ"
PREVIEW_COOKIE = "fk_preview"


# --- flags (same syntax and semantics as tailorbird-web's app/flags.py) --------

def _parse() -> dict[str, str]:
    out = {}
    for part in os.environ.get("FLOCKARA_FLAGS", "").split(","):
        name, sep, mode = part.strip().partition("=")
        if sep and name.strip():
            out[name.strip().lower()] = mode.strip().lower()
    return out


def flag_mode(name: str) -> str:
    return _parse().get(name, "off")


def _preview_hash() -> str:
    key = os.environ.get("FLOCKARA_PREVIEW_KEY", "").strip()
    return hashlib.sha256(f"preview:{key}".encode()).hexdigest() if key else ""


def preview_ok(cookies) -> bool:
    h = _preview_hash()
    return bool(h) and hmac.compare_digest(cookies.get(PREVIEW_COOKIE, ""), h)


def unified_identity_enabled_any() -> bool:
    """True unless the flag is off. Server to server endpoints have no browser,
    so they follow the flag's mode rather than a per viewer decision."""
    return flag_mode("unified_identity") != "off"


def unified_identity_enabled(cookies=None, *, email: str | None = None) -> bool:
    return flag_enabled("unified_identity", cookies, email=email)


def flag_enabled(name: str, cookies=None, *, email: str | None = None, identity_id: str | None = None,
                 admin: bool = False, granted: list | None = None) -> bool:
    """Is `name` on for this viewer? Same meaning as tailorbird-web's app/flags.

    For a Flockara sign in, Flockara itself decides (by the immutable identity id)
    and hands the list of flags that are on over the server to server token call;
    it rides in this app's signed one hour session as `granted`. Nothing here maps
    an email to an authorization any more (2026-09-26). Otherwise: the preview
    cookie, or a Job Portal administrator for "internal". `email` is kept for the
    legacy FLOCKARA_INTERNAL_EMAILS check of callers without a session.
    """
    m = flag_mode(name)
    if m == "off":
        return False
    if m == "on" or m == "pct:100":
        return True
    preview = bool(cookies is not None and preview_ok(cookies))
    if preview or (granted is not None and name in granted):
        return True
    if m == "internal":
        if admin:
            return True
        internal = {e.strip().lower() for e in os.environ.get("FLOCKARA_INTERNAL_EMAILS", "").split(",") if e.strip()}
        return bool(email and email.strip().lower() in internal)
    if m.startswith("pct:") and identity_id and granted is None:
        try:
            pct = max(0, min(100, int(m[4:])))
        except ValueError:
            return False
        return int(hashlib.sha256(f"{name}:{identity_id}".encode()).hexdigest()[:8], 16) % 100 < pct
    return False


def viewer_flag(name: str, request) -> bool:
    """flag_enabled for whoever made this request: their cookies, plus what their
    session proves (administrator; for a Flockara sign in, the flags Flockara
    granted). Public pages have no session and fall back to the cookie alone."""
    session = getattr(getattr(request, "state", None), "session", None) or {}
    granted = session.get("flockara_flags") if session.get("via") == "flockara" else None
    return flag_enabled(name, request.cookies, identity_id=session.get("flockara_id"),
                        admin=bool(session.get("is_admin")), granted=granted)


# --- small helpers -----------------------------------------------------------

def now_iso(offset_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).strftime(_TS)


def sha256(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def new_token(n: int = 32) -> str:
    return secrets.token_urlsafe(n)


def derive_secret(shared: str, purpose: str) -> str | None:
    if len(shared or "") < 32:
        return None
    return hmac.new(shared.encode(), f"flockara-workspace|{purpose}".encode(), hashlib.sha256).hexdigest()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def valid_challenge(c: str) -> bool:
    return len(c) == 43 and all(ch.isalnum() or ch in "-_" for ch in c)


def valid_verifier(v: str) -> bool:
    return 43 <= len(v) <= 128 and all(c.isalnum() or c in "-._~" for c in v)


def safe_next(value: str | None, default: str = "/jobs") -> str:
    v = (value or "").strip()
    if not v.startswith("/") or v.startswith("//") or "\\" in v or any(ord(c) < 32 for c in v):
        return default
    return v


# --- CSRF (double submit, keyed) ------------------------------------------------

CSRF_COOKIE = "fk_csrf"


def csrf_cookie(cookies) -> tuple[str, bool]:
    v = cookies.get(CSRF_COOKIE, "")
    return (v, False) if 20 <= len(v) <= 100 else (new_token(24), True)


def csrf_field(secret: str, cookie_value: str) -> str:
    return hmac.new(secret.encode(), f"csrf|{cookie_value}".encode(), hashlib.sha256).hexdigest()


def csrf_ok(secret: str, cookies, submitted: str, origin: str, host: str) -> bool:
    cookie = cookies.get(CSRF_COOKIE, "")
    if not cookie or not submitted or not hmac.compare_digest(csrf_field(secret, cookie), submitted):
        return False
    if origin:
        import re
        m = re.match(r"^[a-z]+://([^/]+)", origin.lower())
        return bool(m) and m.group(1) == host.lower()
    return True


# --- rate limiting (in process; this app runs as one process) ---------------------

_attempts: dict[str, list[float]] = {}


def rate_ok(bucket: str, key: str, limit: int, window: int) -> bool:
    k = f"{bucket}|{key.lower()}"
    cutoff = time.time() - window
    hits = [t for t in _attempts.get(k, []) if t > cutoff]
    _attempts[k] = hits
    return len(hits) < limit


def rate_record(bucket: str, key: str) -> None:
    _attempts.setdefault(f"{bucket}|{key.lower()}", []).append(time.time())


def rate_reset() -> None:
    _attempts.clear()


# --- signed state cookie for the sign in round trip -------------------------------------

STATE_COOKIE = "fk_sso"


class StateBox:
    def __init__(self, secret: str):
        self._s = URLSafeTimedSerializer(secret)

    def pack(self, data: dict) -> str:
        return self._s.dumps(data, salt="fk-sso-state")

    def unpack(self, token: str) -> dict | None:
        try:
            v = self._s.loads(token, max_age=600, salt="fk-sso-state")
        except (BadSignature, SignatureExpired):
            return None
        return v if isinstance(v, dict) else None


# --- authorization server for account linking ---------------------------------------------

LINK_CODE_TTL = 60
LINK_REDIRECT_PATH = "/link/jobportal/callback"


def link_redirect_uri(flockara_origin: str) -> str:
    return f"{flockara_origin}{LINK_REDIRECT_PATH}"


def issue_link_code(conn: sqlite3.Connection, user_slug: str, challenge: str, redirect_uri: str) -> str:
    code = new_token()
    conn.execute(
        "INSERT INTO flockara_link_code (code_hash, user_slug, challenge, redirect_uri, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sha256(code), user_slug, challenge, redirect_uri, now_iso(), now_iso(LINK_CODE_TTL)))
    conn.execute("DELETE FROM flockara_link_code WHERE expires_at < ?", (now_iso(-3600),))
    conn.commit()
    return code


def redeem_link_code(conn: sqlite3.Connection, code: str) -> dict | None:
    """One use. None when unknown, expired or already redeemed."""
    h = sha256(code or "")
    cur = conn.execute("UPDATE flockara_link_code SET used_at = ? WHERE code_hash = ? AND used_at IS NULL "
                       "AND expires_at > ?", (now_iso(), h, now_iso()))
    conn.commit()
    if cur.rowcount != 1:
        return None
    row = conn.execute("SELECT * FROM flockara_link_code WHERE code_hash = ?", (h,)).fetchone()
    return dict(row) if row else None


# --- back channel from Flockara -----------------------------------------------------------------

BACKCHANNEL_WINDOW = 120


def backchannel_ok(secret: str, timestamp: str, signature: str, body: bytes) -> bool:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - ts) > BACKCHANNEL_WINDOW:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


# --- hand-off to the Workspace ---------------------------------------------------------------------

def sign_body(secret: str, body: bytes) -> dict:
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"content-type": "application/json", "x-flockara-timestamp": ts, "x-flockara-signature": sig}


def job_payload(row) -> dict:
    """What Flockara needs to snapshot a posting. Untrusted on the other side; it
    sanitises again there."""
    import json as _json
    try:
        locs = _json.loads(row["locations"] or "[]")
    except ValueError:
        locs = []
    return {
        "source_url": row["apply_url"] or row["canonical_url"] or "", "ats_provider": row["source_ats"],
        "ats_job_id": row["external_id"], "employer": row["company_name"] or row["board_token"], "title": row["title"] or "",
        "location": "; ".join(str(x) for x in locs[:5]), "workplace_type": row["workplace_type"] or "",
        "salary_text": row["compensation"] if isinstance(row["compensation"], str) and len(row["compensation"]) < 120 else "",
        "description": (row["description_html"] or row["description_text"] or "")[:120_000],
        "source_updated_at": row["updated_at"] or row["posted_at"] or "",
        "source_ref": str(row["id"]),
        # The posting version captured, so Flockara can ask for the canonical fit
        # of this exact version and share cached reviews with search.
        "source_content_hash": row["content_hash"] or "",
    }


# --- status of jobs sent to Tailorbird ----------------------------------------------------------------

JOB_STATUSES = {"sent": "Sent to Tailorbird", "queued": "In queue", "tailoring": "Tailoring", "ready": "Tailored",
                "failed": "Tailoring failed", "applied": "Applied"}
MAX_BULK = 25


def set_job_status(conn: sqlite3.Connection, user_slug: str, posting_id: int, status: str) -> bool:
    if status == "removed":
        conn.execute("DELETE FROM job_flockara_status WHERE user_slug = ? AND posting_id = ?", (user_slug, posting_id))
        conn.commit()
        return True
    if status not in JOB_STATUSES:
        return False
    conn.execute("INSERT INTO job_flockara_status (user_slug, posting_id, status, updated_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(user_slug, posting_id) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
                 (user_slug, posting_id, status, now_iso()))
    conn.commit()
    return True


def job_statuses(conn: sqlite3.Connection, user_slug: str, posting_ids: list[int]) -> dict[int, str]:
    ids = [int(i) for i in posting_ids][:500]
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    return {r["posting_id"]: r["status"] for r in conn.execute(
        f"SELECT posting_id, status FROM job_flockara_status WHERE user_slug = ? AND posting_id IN ({q})", [user_slug, *ids])}
