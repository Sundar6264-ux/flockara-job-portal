"""Routes for Flockara sign in and account linking. Built by a factory so it can
use web.py's connection, session manager and templates without importing web.py."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import accounts, downloads, flockara as fk

log = logging.getLogger("job_portal.flockara")

PUBLIC_PREFIXES = ("/auth/flockara", "/flockara/")


def _token_post(url: str, data: dict) -> dict | None:
    """The one place this app calls flockara.com. Patched in tests."""
    r = httpx.post(url, data=data, timeout=8.0, follow_redirects=False)
    return r.json() if r.status_code == 200 else None


def _post_json(url: str, headers: dict, body: bytes) -> tuple[int, dict]:
    """The one place this app calls Flockara's Workspace API. Patched in tests."""
    r = httpx.post(url, content=body, headers=headers, timeout=10.0, follow_redirects=False)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


# -- AI review of fit results (Flockara runs it, Job Portal only asks and shows) --------------------

AI_REVIEW_MAX_CANDIDATES = 25        # a transport bound, not a business rule: Flockara's eligibility decides
AI_REVIEW_JOB_CHARS = 15_000


def _git_head() -> str:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent.parent,
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


_STARTED = {"commit": _git_head(), "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def fit_intelligence_on(cfg, request) -> bool:
    try:
        return bool(cfg.flockara_shared_secret and fk.viewer_flag("fit_intelligence", request))
    except Exception:  # noqa: BLE001
        return False


def send_ai_review(cfg, get_conn, slug: str, trigger: str, resume_text: str, resume_ver: str,
                   candidates: list[dict], preferences: dict | None = None) -> dict | None:
    """Ask Flockara to review these (resume, posting) pairs. Flockara decides which
    are worth a model call, queues those, and answers at once with what it already
    has. Every answer is written to fit_ai_enrichment so the page can show it.
    Never raises: the search it was started from has long since been answered."""
    from .matching import bridge
    cands = candidates[:AI_REVIEW_MAX_CANDIDATES]
    if not cands:
        return None
    secret = fk.derive_secret(cfg.flockara_shared_secret, "workspace")
    if not secret:
        return None
    body = json.dumps({"legacy_user_id": slug, "trigger": trigger, "resume_text": resume_text,
                       "resume_version": resume_ver, "preferences": preferences or {},
                       "engine_version": __import__("job_portal.matching.engine_v2", fromlist=["x"]).engine_version_string(),
                       "candidates": cands}).encode()
    try:
        status, data = _post_json(f"{cfg.flockara_internal_url or cfg.flockara_origin}/api/workspace/fit/enrich",
                                  fk.sign_body(secret, body), body)
    except Exception:  # noqa: BLE001
        log.warning("fit review request failed")
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    hashes = {int(c["posting_id"]): c["job_hash"] for c in cands}
    conn = get_conn()
    try:
        if isinstance(data.get("state"), str):
            bridge.set_account_state(conn, slug, data["state"])
        for r in data.get("results") or []:
            try:
                pid = int(r["posting_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if pid not in hashes:
                continue
            bridge.store_enrichment(conn, slug, pid, resume_ver, hashes[pid], str(r.get("status")),
                                    reason=r.get("reason"), payload=r.get("fit") if isinstance(r.get("fit"), dict) else None)
    finally:
        conn.close()
    return data


def fetch_flockara_resumes(cfg, slug: str) -> list[dict] | None:
    """The linked Flockara account's structured resumes ([{slug, label,
    resume_json}]), or None when Flockara cannot be asked. Used so a search can
    run on exactly the resume tailoring uses (matching/profile.profile_text),
    which is what lets both flows share one cached AI review."""
    secret = fk.derive_secret(cfg.flockara_shared_secret, "workspace")
    if not secret:
        return None
    body = json.dumps({"legacy_user_id": slug}).encode()
    try:
        status, data = _post_json(f"{cfg.flockara_internal_url or cfg.flockara_origin}/api/workspace/fit/resumes",
                                  fk.sign_body(secret, body), body)
    except Exception:  # noqa: BLE001
        log.warning("flockara resume list failed")
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    out = [r for r in (data.get("resumes") or []) if isinstance(r, dict) and isinstance(r.get("resume_json"), dict)]
    prefs = data.get("preferences") if isinstance(data.get("preferences"), dict) else {}
    for r in out:
        r["preferences"] = prefs
    return out


def save_resume_to_flockara(cfg, slug: str, resume_text: str) -> dict:
    """Ask Flockara to turn pasted resume text into a saved resume on the linked
    account. Only ever called from an explicit button; returns Flockara's answer
    ({"ok", "label"} or {"error", "message"})."""
    secret = fk.derive_secret(cfg.flockara_shared_secret, "workspace")
    if not secret:
        return {"error": "not_configured", "message": "Flockara is not connected here."}
    body = json.dumps({"legacy_user_id": slug, "resume_text": resume_text[:60_000]}).encode()
    try:
        status, data = _post_json(f"{cfg.flockara_internal_url or cfg.flockara_origin}/api/workspace/fit/save-resume",
                                  fk.sign_body(secret, body), body)
    except Exception:  # noqa: BLE001
        return {"error": "unreachable", "message": "Flockara is not reachable right now. Please try again."}
    if status == 200 and data.get("ok"):
        return data
    return {"error": data.get("error") or "failed", "message": data.get("message") or "Flockara could not save it."}


def start_ai_review(cfg, get_conn, slug, trigger, resume_text, resume_ver, candidates, preferences=None) -> None:
    """send_ai_review on a daemon thread: the page never waits for Flockara."""
    import threading
    threading.Thread(target=send_ai_review, args=(cfg, get_conn, slug, trigger, resume_text, resume_ver, candidates,
                                                  preferences), daemon=True, name="fit-review").start()


def make_router(get_conn, sessions, cfg, templates) -> APIRouter:
    router = APIRouter()
    secret_for = lambda purpose: fk.derive_secret(cfg.flockara_shared_secret, purpose)  # noqa: E731
    box = fk.StateBox(cfg.flockara_shared_secret or "unset-" + "x" * 40)
    csrf_secret = lambda: secret_for("csrf") or ""  # noqa: E731

    def secure(request: Request) -> bool:
        proto = request.headers.get("x-forwarded-proto") or request.headers.get("cf-visitor", "")
        return cfg.cookie_secure or request.url.scheme == "https" or "https" in proto

    def enabled(request: Request) -> bool:
        return bool(cfg.flockara_shared_secret) and fk.viewer_flag("unified_identity", request)

    def idp_base() -> str:
        return cfg.flockara_internal_url or cfg.flockara_origin

    def page(request: Request, name: str, ctx: dict, status: int = 200):
        cookie, fresh = fk.csrf_cookie(request.cookies)
        response = templates.TemplateResponse(request, name, {
            "csrf": fk.csrf_field(csrf_secret(), cookie), **ctx}, status_code=status)
        if fresh:
            response.set_cookie(fk.CSRF_COOKIE, cookie, httponly=True, samesite="lax", secure=secure(request),
                                path="/", max_age=8 * 3600)
        response.headers["Cache-Control"] = "no-store"
        return response

    def notice(request: Request, title: str, message: str, status: int = 400):
        return page(request, "flockara_notice.html", {"title": title, "message": message}, status)

    def client_ip(request: Request) -> str:
        peer = request.client.host if request.client else ""
        if peer in ("127.0.0.1", "::1"):
            fwd = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "")
            if fwd:
                return fwd.split(",")[0].strip()
        return peer or "unknown"

    # -- "Continue with Flockara" -------------------------------------------------------------

    @router.get("/flockara/preview", include_in_schema=False)
    def preview(request: Request, key: str = ""):
        import hmac, os
        expected = os.environ.get("FLOCKARA_PREVIEW_KEY", "").strip()
        if not expected or not hmac.compare_digest(key, expected):
            return Response(status_code=404)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(fk.PREVIEW_COOKIE, fk._preview_hash(), httponly=True, samesite="lax",
                            secure=secure(request), path="/", max_age=7 * 86400)
        return response

    @router.get("/flockara/banner/dismiss", include_in_schema=False)
    def banner_dismiss(request: Request):
        response = RedirectResponse("/jobs", status_code=303)
        response.set_cookie("fk_banner_off", "1", max_age=30 * 86400, httponly=True, samesite="lax",
                            secure=secure(request), path="/")
        return response

    @router.get("/auth/flockara/start", include_in_schema=False)
    def sso_start(request: Request, next: str = ""):
        if not enabled(request):
            return Response(status_code=404)
        state, nonce, verifier = fk.new_token(24), fk.new_token(24), fk.new_token(48)
        query = urlencode({
            "response_type": "code", "client_id": "jobportal",
            "redirect_uri": f"{cfg.jobportal_origin}/auth/flockara/callback", "scope": "openid jobportal",
            "state": state, "nonce": nonce, "code_challenge": fk.pkce_challenge(verifier),
            "code_challenge_method": "S256",
        })
        response = RedirectResponse(f"{cfg.flockara_origin}/oauth/authorize?{query}", status_code=303)
        response.set_cookie(fk.STATE_COOKIE, box.pack({"s": state, "n": nonce, "v": verifier, "x": fk.safe_next(next)}),
                            max_age=600, httponly=True, samesite="lax", secure=secure(request), path="/auth/flockara")
        return response

    @router.get("/auth/flockara/callback", include_in_schema=False)
    def sso_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        if not enabled(request):
            return Response(status_code=404)
        saved = box.unpack(request.cookies.get(fk.STATE_COOKIE, ""))

        def fail(msg: str, status: int = 400):
            r = notice(request, "Sign in could not finish", msg, status)
            r.delete_cookie(fk.STATE_COOKIE, path="/auth/flockara")
            return r

        # The state cookie is what ties this callback to the browser that started
        # it. Without it (or with a different state) the code is not even tried.
        if not saved or not state or not fk.hmac.compare_digest(saved["s"], state):
            return fail("That sign in did not start in this browser. Please start again from the sign in page.")
        if error or not code:
            return fail("Flockara did not sign you in. Please try again.")
        try:
            claims = _token_post(f"{idp_base()}/oauth/token", {
                "grant_type": "authorization_code", "code": code, "client_id": "jobportal",
                "client_secret": secret_for("client:jobportal") or "",
                "redirect_uri": f"{cfg.jobportal_origin}/auth/flockara/callback", "code_verifier": saved["v"]})
        except Exception:  # noqa: BLE001
            log.warning("flockara token exchange failed")
            claims = None
        if not claims or not fk.hmac.compare_digest(str(claims.get("nonce", "")), saved["n"]) \
                or claims.get("product") != "jobportal" or not claims.get("legacy_user_id"):
            return fail("Flockara could not confirm your sign in. Please try again.")
        slug = str(claims["legacy_user_id"])
        conn = get_conn()
        try:
            existing = accounts.session_identity(conn, slug)
            method = claims.get("link_method")
            if method == "provisioned":
                try:
                    accounts.create_managed(conn, slug, email=str(claims.get("email", "")),
                                            label=str(claims.get("name") or claims.get("email", "")))
                except accounts.AccountError:
                    return fail("This Job Portal account cannot be opened with Flockara.")
            elif existing is None:
                return fail("The Job Portal account connected to your Flockara account no longer exists. "
                            "Sign in to Flockara and disconnect it, then try again.")
            elif existing["managed"]:
                return fail("This Job Portal account cannot be opened with Flockara.")
            identity = accounts.session_identity(conn, slug)
            if identity["is_admin"] and not cfg.flockara_sso_allow_admin:
                return fail("Administrator accounts sign in to Job Portal with their own password.", 403)
            accounts.note_login(conn, slug)
        finally:
            conn.close()
        response = RedirectResponse(saved.get("x") or "/jobs", status_code=303)
        sessions.issue(response, slug, identity["auth_version"], sso_epoch=identity["sso_epoch"], secure=secure(request),
                       flockara_id=claims.get("sub"),
                       flockara_flags=claims.get("flags") if isinstance(claims.get("flags"), list) else None)
        response.delete_cookie(fk.STATE_COOKIE, path="/auth/flockara")
        return response

    # -- linking: Job Portal proves a password for flockara.com ------------------------------------

    def _link_params_ok(client_id, redirect_uri, challenge, method, state) -> bool:
        return (client_id == "flockara" and redirect_uri == fk.link_redirect_uri(cfg.flockara_origin)
                and method == "S256" and fk.valid_challenge(challenge) and 0 < len(state) <= 200)

    @router.get("/flockara/link/authorize", include_in_schema=False)
    def link_authorize(request: Request, response_type: str = "", client_id: str = "", redirect_uri: str = "",
                       state: str = "", code_challenge: str = "", code_challenge_method: str = ""):
        if not enabled(request):
            return Response(status_code=404)
        if response_type != "code" or not _link_params_ok(client_id, redirect_uri, code_challenge,
                                                          code_challenge_method, state):
            return notice(request, "Connection not valid", "This request is not valid. Return to Flockara and try again.")
        return page(request, "flockara_link.html", {
            "state": state, "challenge": code_challenge, "redirect_uri": redirect_uri, "client_id": client_id,
            "method": code_challenge_method})

    @router.post("/flockara/link/authorize", include_in_schema=False)
    def link_authorize_post(request: Request, identifier: str = Form(""), password: str = Form(""),
                            state: str = Form(""), challenge: str = Form(""), redirect_uri: str = Form(""),
                            client_id: str = Form(""), method: str = Form(""), csrf: str = Form(""),
                            cancel: str = Form("")):
        if not enabled(request):
            return Response(status_code=404)
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
        if not fk.csrf_ok(csrf_secret(), request.cookies, csrf, request.headers.get("origin") or
                          request.headers.get("referer") or "", host):
            return notice(request, "That form expired", "Go back, reload the page and try again.", 403)
        if not _link_params_ok(client_id, redirect_uri, challenge, method, state):
            return notice(request, "Connection not valid", "This request is not valid. Return to Flockara and try again.")
        if cancel:
            return RedirectResponse(f"{redirect_uri}?{urlencode({'error': 'access_denied', 'state': state})}", status_code=303)
        ip = client_ip(request)
        who = (identifier or "").strip().lower()[:120]
        if not fk.rate_ok("link_user", who, 5, 900) or not fk.rate_ok("link_ip", ip, 30, 900):
            return page(request, "flockara_link.html", {
                "state": state, "challenge": challenge, "redirect_uri": redirect_uri, "client_id": client_id,
                "method": method, "error": "Too many attempts. Wait a few minutes and try again."}, 429)
        conn = get_conn()
        try:
            account = accounts.verify(conn, identifier, password)
            if account is None:
                fk.rate_record("link_user", who)
                fk.rate_record("link_ip", ip)
                return page(request, "flockara_link.html", {
                    "state": state, "challenge": challenge, "redirect_uri": redirect_uri, "client_id": client_id,
                    "method": method, "error": "That username or password is not right."})
            code = fk.issue_link_code(conn, account["slug"], challenge, redirect_uri)
        finally:
            conn.close()
        return RedirectResponse(f"{redirect_uri}?{urlencode({'code': code, 'state': state})}", status_code=303)

    @router.post("/flockara/link/token", include_in_schema=False)
    def link_token(request: Request, grant_type: str = Form(""), code: str = Form(""), client_id: str = Form(""),
                   client_secret: str = Form(""), redirect_uri: str = Form(""), code_verifier: str = Form("")):
        if not enabled(request):
            return Response(status_code=404)
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        expected = secret_for("client:flockara-link")
        if client_id != "flockara" or not expected or not fk.hmac.compare_digest(expected, client_secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers=headers)
        if grant_type != "authorization_code" or not fk.valid_verifier(code_verifier):
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        conn = get_conn()
        try:
            row = fk.redeem_link_code(conn, code)
            if row is None or row["redirect_uri"] != redirect_uri \
                    or not fk.hmac.compare_digest(fk.pkce_challenge(code_verifier), row["challenge"]):
                return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
            account = accounts.get(conn, row["user_slug"])
        finally:
            conn.close()
        if account is None:
            return JSONResponse({"error": "invalid_grant"}, status_code=400, headers=headers)
        return JSONResponse({"legacy_user_id": account["slug"], "email": account["email"], "name": account["label"]},
                            headers=headers)

    # -- back channel from Flockara -----------------------------------------------------------------

    @router.post("/flockara/backchannel", include_in_schema=False)
    async def backchannel(request: Request):
        secret = secret_for("backchannel")
        body = await request.body()
        if not secret or not fk.unified_identity_enabled_any() or not fk.backchannel_ok(
                secret, request.headers.get("x-flockara-timestamp", ""),
                request.headers.get("x-flockara-signature", ""), body):
            return Response(status_code=401)
        try:
            data = json.loads(body)
            action, slug = data["action"], (json.dumps(data["user"]) if isinstance(data["user"], dict) else str(data["user"]))
        except Exception:  # noqa: BLE001
            return Response(status_code=400)
        conn = get_conn()
        try:
            if action == "job_status":
                try:
                    info = json.loads(slug)                # {"user": ..., "posting": ..., "status": ...}
                    ok = accounts.session_identity(conn, str(info["user"])) is not None and \
                        fk.set_job_status(conn, str(info["user"]), int(info["posting"]), str(info["status"]))
                except (ValueError, KeyError, TypeError):
                    ok = False
                if not ok:
                    return Response(status_code=400)
            elif action == "fit_enrichment":
                from .matching import bridge
                try:
                    info = json.loads(slug)    # {"user", "posting", "resume_version", "job_hash", "status", "reason", "fit"}
                    user = str(info["user"])
                    ok = accounts.session_identity(conn, user) is not None and bridge.store_enrichment(
                        conn, user, int(info["posting"]), str(info["resume_version"]), str(info["job_hash"]),
                        str(info["status"]), reason=info.get("reason"),
                        payload=info.get("fit") if isinstance(info.get("fit"), dict) else None)
                except (ValueError, KeyError, TypeError):
                    ok = False
                if not ok:
                    return Response(status_code=400)
            elif action == "revoke":
                accounts.bump_sso_epoch(conn, slug)
            elif action == "delete":
                accounts.delete_managed(conn, slug)     # refuses anything that is not Flockara created
            else:
                return Response(status_code=400)
        finally:
            conn.close()
        return JSONResponse({"ok": True})

    # -- canonical fit, pulled by Flockara ------------------------------------------------------------

    @router.post("/flockara/fit", include_in_schema=False)
    async def canonical_fit(request: Request):
        """Signed server to server call from Flockara: the canonical candidate profile
        and job fit (see matching/bridge.py). Local rules only, no model call."""
        from .matching import bridge
        secret = secret_for("fit")
        body = await request.body()
        if not secret or len(body) > 2_000_000 or not fk.backchannel_ok(
                secret, request.headers.get("x-flockara-timestamp", ""),
                request.headers.get("x-flockara-signature", ""), body):
            return Response(status_code=401)
        try:
            data = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "bad_request"}, status_code=400)
        conn = get_conn()
        try:
            try:
                return JSONResponse(bridge.fit_request(conn, data), headers={"Cache-Control": "no-store"})
            except bridge.BadRequest as exc:
                return JSONResponse({"error": "bad_request", "message": str(exc)}, status_code=400)
        finally:
            conn.close()

    # -- what this process runs, for Flockara's /admin/versions --------------------------------------

    @router.post("/flockara/version", include_in_schema=False)
    async def version(request: Request):
        """Signed like /flockara/fit. The commit this web process started with and
        the one on disk now, the fit engine version, and when it started, so
        Flockara can show whether every service runs the same code (2026-09-26)."""
        from .matching import engine_v2
        secret = secret_for("fit")
        body = await request.body()
        if not secret or len(body) > 10_000 or not fk.backchannel_ok(
                secret, request.headers.get("x-flockara-timestamp", ""),
                request.headers.get("x-flockara-signature", ""), body):
            return Response(status_code=401)
        disk = _git_head()
        return JSONResponse({"commit": _STARTED["commit"], "disk_commit": disk, "started_at": _STARTED["at"],
                             "engine_version": engine_v2.engine_version_string(), "pid": os.getpid(),
                             "problems": [] if disk == _STARTED["commit"] else ["running an older commit; restart it"]},
                            headers={"Cache-Control": "no-store"})

    # -- "Tailor and add to queue" -------------------------------------------------------------------

    @router.post("/workspace/tailor", include_in_schema=False)
    async def tailor_and_queue(request: Request):
        """One job (posting_id) or several (ids, from the selection bar) to Flockara's Workspace."""
        if not (cfg.flockara_shared_secret and fk.viewer_flag("application_queue", request)):
            return Response(status_code=404)
        form = await request.form()
        raw = list(form.getlist("posting_id")) + list(form.getlist("ids"))
        try:
            wanted = list(dict.fromkeys(int(v) for v in raw if str(v).strip()))
        except ValueError:
            return notice(request, "Job not found", "That selection is not valid.", 400)
        if not wanted:
            return notice(request, "Nothing selected", "Select at least one job first.", 400)
        if len(wanted) > fk.MAX_BULK:
            return notice(request, "Too many jobs", f"Send at most {fk.MAX_BULK} jobs at a time.", 400)
        slug = request.state.session["slug"]
        conn = get_conn()
        try:
            rows = [r for r in (conn.execute("SELECT * FROM postings WHERE id = ?", (i,)).fetchone() for i in wanted) if r is not None]
        finally:
            conn.close()
        if not rows:
            return notice(request, "Job not found", "Those postings are no longer stored.", 404)
        jobs = [fk.job_payload(r) for r in rows]
        body = json.dumps({"legacy_user_id": slug, ("job" if len(jobs) == 1 else "jobs"): jobs[0] if len(jobs) == 1 else jobs}).encode()
        try:
            status, data = _post_json(f"{idp_base()}/api/workspace/intake", fk.sign_body(secret_for("workspace") or "", body), body)
        except Exception:  # noqa: BLE001
            log.warning("workspace intake call failed")
            return notice(request, "Could not add the job", "Flockara is not reachable right now. Please try again in a moment.", 502)
        if status == 403 and data.get("error") == "not_linked":
            return notice(request, "Connect a Flockara account first",
                          "Tailor and add to queue needs a Flockara account with Tailorbird and this Job Portal login connected. "
                          f"Connect it at {cfg.flockara_origin}/connect?source=jobportal and try again.", 403)
        target = str(data.get("url", ""))
        if status != 200 or not target.startswith(cfg.flockara_origin + "/workspace/intake/"):
            return notice(request, "Could not add the job", "Flockara could not accept this. Please try again.", 502)
        conn = get_conn()
        try:
            ids = [r["id"] for r in rows]
            for pid in ids:
                fk.set_job_status(conn, slug, pid, "sent")
            downloads.mark(conn, slug, ids)         # the description has left Job Portal, so it counts as downloaded
        finally:
            conn.close()
        return RedirectResponse(target, status_code=303)

    return router
