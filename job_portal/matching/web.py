"""The `/fit` router. Mounted by `job_portal.web` with one `include_router`
line; every route here is under `/fit`, so the existing session middleware
(`PUBLIC_PREFIXES` allowlist) already protects all of it and populates
`request.state.session`.

Same route shape as the rest of the app: read the session, render the same
template on error so a non-2xx never reaches the client-side swap, keep the
work off the request thread (a route starts or polls an operation - the worker
assesses).
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from .. import account_requests, config, db
from ..resume import ResumeError, extract_text, guess_candidate_name
from . import bridge, persistence, service
from .textutil import MIN_RESUME_CHARS, normalize_ws

HERE_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"

cfg = config.load()
router = APIRouter()
templates = Jinja2Templates(directory=str(HERE_TEMPLATES))


def _fmt_locs(raw):
    try:
        vals = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return ""
    if not isinstance(vals, list):
        return ""
    shown = [str(v) for v in vals[:3] if v]
    extra = len(vals) - len(shown)
    return ", ".join(shown) + (f" +{extra}" if extra > 0 else "")


def _pending_request_count() -> int:
    """Mirror of job_portal.web's Jinja global. This router keeps its own
    Jinja2Templates instance, so _nav.html rendered from a /fit page needs the
    global registered here too (it is called inside the is_admin guard)."""
    conn = db.connect(cfg.db_path)
    try:
        return account_requests.count_pending(conn)
    except Exception:  # noqa: BLE001 - a nav badge must never 500 a page
        return 0
    finally:
        conn.close()


templates.env.filters["locs"] = _fmt_locs
templates.env.globals["pending_request_count"] = _pending_request_count


def _conn():
    return db.connect(cfg.db_path)


def _session(request: Request) -> dict:
    return request.state.session


def _resume_ctx(text: str, error: str | None = None) -> dict:
    version = ""
    if text:
        try:
            version = service.current_resume_version(text)
        except ValueError:
            version = ""
    return {
        "resume_text": text or "",
        "candidate": guess_candidate_name(text) if text else "",
        "words": len(text.split()) if text else 0,
        "version": version,
        "error": error,
    }


# --- the deep check (Flockara) ------------------------------------------------
# This tab is the detailed view of the same assessment the Jobs page chip and the
# job drawer show, so a pair already checked in depth there is shown here as
# checked, and this tab can ask for that check itself. Everything below is a no
# op when the flag is off or Flockara is unreachable.

def _fit_on(request: Request) -> bool:
    from .. import flockara_web
    return flockara_web.fit_intelligence_on(cfg, request)


def _apply_verification(conn, request: Request, views: list[dict]) -> None:
    """Fold in a verified result for any of these operations, and say which ones
    can ask for one. Keyed the way search keys it: the evidence index version of
    the resume text and the posting version."""
    live = [v for v in views if v.get("engine") == "v2" and v.get("index_version") and v.get("job_hash")]
    if not live or not _fit_on(request):
        for v in views:
            v["verified"], v["can_verify"], v["verify_pending"] = False, False, False
        return
    slug = _session(request)["slug"]
    by_version: dict[str, dict[int, str]] = {}
    for v in live:
        by_version.setdefault(v["index_version"], {})[v["posting_id"]] = v["job_hash"]
    found: dict[str, dict] = {}
    for version, keys in by_version.items():
        for pid, got in bridge.enrichment_for(conn, slug, version, keys).items():
            found[f"{version}:{pid}"] = got
    for v in views:
        got = found.get(f"{v.get('index_version')}:{v.get('posting_id')}") or {}
        payload = got.get("payload") if got.get("status") == "completed" else None
        v["verify_pending"] = got.get("status") == "pending"
        v["verified"] = bool(payload and (payload.get("verification") or {}).get("status") == "verified")
        if v["verified"]:
            # the verified fit replaces the local read, the way the chip does
            v["final"] = payload.get("final") or v["final"]
            v["verdict"] = v["final"].get("verdict", v["verdict"])
            v["rationale"] = v["final"].get("reason", v["rationale"])
            v["matrix"] = service._matrix_v2(payload)
            v["counts"] = payload.get("counts") or v["counts"]
            v["preferred_gaps"] = payload.get("preferred_gaps") or []
        v["can_verify"] = bool(v.get("engine") == "v2" and v["status"] == "completed"
                               and not v["verified"] and not v["verify_pending"] and v in live)


def _op_response(request: Request, conn, view: dict | None, **extra):
    if view is not None:
        _apply_verification(conn, request, [view])
    return templates.TemplateResponse(request, "_fit_operation.html", {"op": view, **extra})


@router.get("/fit", response_class=HTMLResponse)
def fit_page(request: Request):
    service.ensure_ready(cfg.db_path)
    conn = _conn()
    try:
        wstatus = service.worker_status(conn)
        history = service.list_history(conn, _session(request)["slug"], current_version="")
        _apply_verification(conn, request, history)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "fit.html", {
        "session": _session(request),
        "worker_status": wstatus,
        "history": history,
        "resume": _resume_ctx(""),
        "candidates": [],
        "search_note": "",
        "index_ready": wstatus["index_count"] > 0,
    })


@router.post("/fit/resume", response_class=HTMLResponse)
async def fit_resume(request: Request, pasted: str = Form("")):
    service.ensure_ready(cfg.db_path)
    form = await request.form()
    upload = form.get("file")
    text, error = "", None
    try:
        if upload is not None and getattr(upload, "filename", ""):
            text = extract_text(upload.filename, await upload.read())
        elif pasted.strip():
            text = pasted.strip()
        else:
            error = "Choose a file or paste your resume text."
    except ResumeError as exc:
        error = str(exc)

    if text and len(normalize_ws(text)) < MIN_RESUME_CHARS:
        error = "That is too short to be a resume. Paste the full text."
        text = ""

    # A changed resume makes prior base-resume assessments stale.
    if text:
        conn = _conn()
        try:
            version = service.current_resume_version(text)
            persistence.mark_stale_for_resume_change(conn, _session(request)["slug"], version)
        except ValueError:
            pass
        finally:
            conn.close()

    return templates.TemplateResponse(request, "_fit_resume.html", _resume_ctx(text, error))


@router.post("/fit/search", response_class=HTMLResponse)
async def fit_search(request: Request):
    service.ensure_ready(cfg.db_path)
    form = await request.form()
    resume_text = (form.get("resume_text") or "").strip()
    keywords = (form.get("keywords") or "").strip()
    try:
        limit = max(5, min(int(form.get("limit") or 20), 50))
    except ValueError:
        limit = 20
    conn = _conn()
    try:
        result = service.search_candidates(conn, resume_text, keywords=keywords, limit=limit)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_fit_results.html", {
        "candidates": result["candidates"],
        "search_note": result["note"],
        "index_ready": result["index_ready"],
        "keywords": keywords,
    })


@router.post("/fit/assess", response_class=HTMLResponse)
async def fit_assess(request: Request):
    service.ensure_ready(cfg.db_path)
    form = await request.form()
    resume_text = (form.get("resume_text") or "").strip()
    try:
        posting_id = int(form.get("posting_id") or 0)
    except ValueError:
        posting_id = 0
    slug = _session(request)["slug"]
    conn = _conn()
    try:
        if posting_id <= 0:
            return templates.TemplateResponse(request, "_fit_operation.html", {
                "op": None, "inline_error": "That posting id is not valid.",
            }, status_code=200)
        try:
            base = service.normalize_or_raise(resume_text)
        except ValueError as exc:
            return templates.TemplateResponse(request, "_fit_operation.html", {
                "op": None, "inline_error": str(exc),
            }, status_code=200)
        op_id, _created = service.start_assessment(
            conn, owner_slug=slug, resume_text=base, posting_id=posting_id,
        )
        version = service.current_resume_version(base)
        response = _op_response(request, conn, service.get_operation_view(conn, slug, op_id, version))
    finally:
        conn.close()
    return response


@router.get("/fit/op/{op_id}", response_class=HTMLResponse)
def fit_op(request: Request, op_id: int, rv: str = ""):
    slug = _session(request)["slug"]
    conn = _conn()
    try:
        view = service.get_operation_view(conn, slug, op_id, rv)
        response = None if view is None else _op_response(request, conn, view)
    finally:
        conn.close()
    if response is None:
        return HTMLResponse("<p class='empty'>That assessment was not found.</p>", status_code=404)
    return response


@router.post("/fit/clarify/{op_id}", response_class=HTMLResponse)
async def fit_clarify(request: Request, op_id: int):
    service.ensure_ready(cfg.db_path)
    form = await request.form()
    slug = _session(request)["slug"]
    answers: list[tuple[str, str]] = []
    for key in form.keys():
        if key.startswith("q_"):
            question = form.get("label_" + key[2:]) or key[2:]
            answers.append((str(question), str(form.get(key) or "")))
    conn = _conn()
    try:
        try:
            new_id, _ = service.submit_clarification(conn, owner_slug=slug, op_id=op_id, answers=answers)
        except (LookupError, ValueError) as exc:
            old = service.get_operation_view(conn, slug, op_id, "")
            return templates.TemplateResponse(request, "_fit_operation.html", {
                "op": old, "inline_error": str(exc),
            }, status_code=200)
        response = _op_response(request, conn, service.get_operation_view(conn, slug, new_id, ""))
    finally:
        conn.close()
    return response


@router.post("/fit/verify/{op_id}", response_class=HTMLResponse)
def fit_verify(request: Request, op_id: int):
    """Ask Flockara to check this one pair in depth (trigger `detail`, the same
    one the job drawer uses, so it is billed and capped the same way and the
    result is shared with the Jobs page)."""
    slug = _session(request)["slug"]
    conn = _conn()
    try:
        view = service.get_operation_view(conn, slug, op_id, "")
        if view is None:
            return HTMLResponse("<p class='empty'>That assessment was not found.</p>", status_code=404)
        if view.get("engine") != "v2" or not view.get("index_version") or not _fit_on(request):
            return _op_response(request, conn, view,
                                inline_note="A deep check is not available for this assessment.")
        row = persistence.get_operation(conn, op_id)
        resume_text = (row["resume_text"] or "") + (("\n\n" + row["resume_addendum"]) if row["resume_addendum"] else "")
        fit = {"job": {"content_hash": view["job_hash"], "title": view["posting_title"] or ""},
               "preliminary": view["final"], "possible_conflicts": view["final"].get("conflicts") or []}
        from ..web import _offer_for_review
        _offer_for_review(conn, slug, "detail", resume_text, view["index_version"], [view["posting_id"]],
                          {view["posting_id"]: fit}, {})
        view["verify_pending"], view["can_verify"] = True, False
        return templates.TemplateResponse(request, "_fit_operation.html", {"op": view})
    finally:
        conn.close()


@router.get("/fit/history", response_class=HTMLResponse)
def fit_history(request: Request, rv: str = ""):
    slug = _session(request)["slug"]
    conn = _conn()
    try:
        history = service.list_history(conn, slug, rv)
        _apply_verification(conn, request, history)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_fit_history.html", {"history": history})


@router.post("/fit/index/rebuild")
def fit_index_rebuild(request: Request):
    if not _session(request).get("is_admin"):
        return JSONResponse({"error": "Admins only."}, status_code=403)
    w = service.worker.current()
    if w is None:
        service.ensure_ready(cfg.db_path)
        w = service.worker.current()
    if w is not None:
        w.request_index_refresh()
    return JSONResponse({"ok": True, "message": "Index refresh requested."})
