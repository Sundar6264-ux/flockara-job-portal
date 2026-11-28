"""Session cookies for the dashboard.

Same shape as tailorbird-web's: a signed (not encrypted) cookie carrying only
the account slug, re-checked against the database on every request. Identity
lives in the cookie, authority lives in the database - so removing an account
or revoking its admin flag takes effect on the next request rather than
whenever the cookie happens to expire.

The signing secret is generated once into `.session_secret` (gitignored, and
part of what MIGRATION_SOP tells you to carry to a new server). Losing it only
logs everyone out.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from pathlib import Path

from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import accounts

COOKIE_NAME = "job_portal_session"
_SALT = "js-session"
MAX_AGE = 12 * 60 * 60      # 12 hours of inactivity; refreshed on every request
# A session minted by Flockara sign in is short: it expires an hour after issue
# and the person passes through Flockara again, which re-checks their access.
SSO_MAX_AGE = 60 * 60


def load_or_create_secret(path: Path) -> str:
    if path.exists():
        value = path.read_text().strip()
        if value:
            return value
    secret = secrets.token_urlsafe(48)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret + "\n")
    path.chmod(0o600)
    return secret


class SessionManager:
    def __init__(self, secret: str, *, secure_cookie: bool) -> None:
        self._serializer = URLSafeTimedSerializer(secret)
        # tailorbird-web sets secure=True because Funnel terminates TLS in
        # front of it. This app is reached over plain http:// on the tailnet,
        # where a secure cookie would simply never be sent and login would
        # fail with no visible error. Tailscale already encrypts that traffic
        # with WireGuard, so the cookie is not travelling in clear over any
        # untrusted link. Turn it on via JOBPORTAL_COOKIE_SECURE if you put an
        # HTTPS proxy in front.
        self._secure = secure_cookie

    def read(self, request: Request, conn: sqlite3.Connection) -> dict | None:
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return None
        try:
            payload = self._serializer.loads(token, max_age=MAX_AGE, salt=_SALT)
        except (BadSignature, SignatureExpired):
            return None
        if not isinstance(payload, dict):
            return None
        slug = payload.get("slug")
        if not slug:
            return None
        # Re-read from the database: the cookie is only a claim of identity.
        identity = accounts.session_identity(conn, slug)
        if identity is None:
            return None
        # A password change/reset bumps auth_version; a cookie issued before
        # that no longer matches and the session is dead. A cookie with no "av"
        # (issued before this check existed) is treated as version 0.
        if payload.get("av", 0) != identity["auth_version"]:
            return None
        if payload.get("via") == "flockara":
            # Product scoped: valid for an hour from issue, and only while
            # Flockara has not bumped this user's sso epoch (revoked/suspended).
            if time.time() > payload.get("exp", 0) or payload.get("se") != identity["sso_epoch"]:
                return None
        elif identity["managed"]:
            return None     # a Flockara created account has no other way in
        identity["via"] = payload.get("via")
        if identity["via"] == "flockara":
            identity["flockara_id"] = payload.get("fid")
            identity["flockara_flags"] = payload.get("ff") or []
        return identity

    def issue(self, response: Response, slug: str, auth_version: int = 0, *,
              sso_epoch: int | None = None, secure: bool | None = None,
              flockara_id: str | None = None, flockara_flags: list | None = None) -> None:
        payload = {"slug": slug, "av": auth_version}
        max_age = MAX_AGE
        if sso_epoch is not None:
            payload.update(via="flockara", se=sso_epoch, exp=int(time.time()) + SSO_MAX_AGE)
            # Who Flockara said this is (the immutable identity id) and which flags
            # Flockara decided are on for them, for flockara.viewer_flag. Signed with
            # the rest of the cookie and gone with it after SSO_MAX_AGE (one hour).
            if flockara_id:
                payload["fid"] = str(flockara_id)[:64]
            if flockara_flags:
                payload["ff"] = [str(f)[:40] for f in flockara_flags][:20]
            max_age = SSO_MAX_AGE
        token = self._serializer.dumps(payload, salt=_SALT)
        response.set_cookie(
            COOKIE_NAME, token,
            max_age=max_age, httponly=True, samesite="lax",
            secure=self._secure if secure is None else (self._secure or secure), path="/",
        )

    def clear(self, response: Response) -> None:
        response.delete_cookie(COOKIE_NAME, path="/")
