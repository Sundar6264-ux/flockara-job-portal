"""The dashboard: search the stored postings, score them against a resume, and
download the selected job descriptions as a ZIP.

Read-mostly by design. The only write path is the "refresh live data" button,
which runs the same `sync` the cron job runs, in a background thread, guarded
so two can never overlap.

State lives in the page, not the server: the resume text rides along in a
hidden field on every search. That means no sessions, no cookies, no
server-side store to migrate or expire - restart the process mid-session and
the next click still works.
"""

from __future__ import annotations

import json
import os
from html import escape as html_escape
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__, account_requests, accounts, auth, config, db, downloads, flockara, flockara_web, mailer, semantic, setup_tokens, workauth
from .health import SYNC_FULL_SWEEP_MIN_BOARDS, assess as assess_health
from .export import MAX_SELECTION, build_zip, fetch_for_export
from .resume import ResumeError, extract_text, guess_candidate_name
from . import search as search_mod
from .search import (
    LOW_CONFIDENCE_SIMILARITY,
    RESUME_SCORE_POOL_LIMIT,
    Filters,
    country_options,
    facet_counts,
    location_options,
    score_against_resume,
    search,
    search_count,
)
from .matching.web import router as fit_router
from .matching import bridge as fit_bridge
from .matching import engine_v2 as fit_engine, rerank as fit_rerank
from .sync import run_sync
from .util import setup_logging

HERE = Path(__file__).resolve().parent
cfg = config.load()
log = setup_logging(cfg.log_level, cfg.log_file, console=False)

sessions = auth.SessionManager(
    auth.load_or_create_secret(cfg.session_secret_file), secure_cookie=cfg.cookie_secure
)
auth.MAX_AGE = cfg.session_hours * 3600

app = FastAPI(title="job-portal dashboard", docs_url=None, redoc_url=None)

# Everything except these needs a session. A allowlist-by-prefix middleware
# rather than a per-route dependency: a route added later is protected by
# default instead of silently public because someone forgot the decorator.
PUBLIC_PREFIXES = ("/login", "/static/", "/health", "/favicon.ico", "/apple-touch-icon",
                   "/service-worker.js", "/manifest.webmanifest", "/create-account",
                   "/set-password", "/help", "/robots.txt", "/auth/flockara", "/flockara/")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.middleware("http")
async def require_session(request: Request, call_next):
    path = request.url.path
    if path == "/" or path.startswith(PUBLIC_PREFIXES):
        return await call_next(request)
    conn = get_conn()
    try:
        session = sessions.read(request, conn)
    finally:
        conn.close()
    if session is None:
        if request.headers.get("accept", "").startswith("text/html") or request.method == "GET":
            target = "/?next=" + quote(path, safe="")
            return RedirectResponse(target, status_code=303)
        return JSONResponse({"error": "Sign in again."}, status_code=401)
    request.state.session = session
    return await call_next(request)
class _VersionedStatic(StaticFiles):
    """A ?v= URL never changes content (a new file gets a new v, see asset_v), so
    it can be cached for a year without revalidation. Same rule as flockara.com."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.mount("/static", _VersionedStatic(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def _fk_prompt(request, session) -> bool:
    """Show the optional 'Create or connect a Flockara account' banner? Only to a
    legacy login (not one that came through Flockara), only while the feature is
    on for this viewer, and not after they dismissed it."""
    return bool(
        session and not session.get("via") and cfg.flockara_shared_secret
        and flockara.viewer_flag("unified_identity", request) and not request.cookies.get("fk_banner_off"))


templates.env.globals["fk_prompt"] = _fk_prompt

@app.on_event("startup")
def _start_fit_worker() -> None:
    """Start the fit engine's worker thread with the web process (2026-09-26).
    It used to start only when someone opened the Fit check page, so after a
    restart its index refresh (which follows each completed sync) never ran: the
    index sat at 23 September while 50,000 new postings arrived. Off with
    JOBPORTAL_FIT_WORKER=off."""
    if os.environ.get("JOBPORTAL_FIT_WORKER", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    try:
        from .matching import service as _fit_service
        _fit_service.ensure_ready(cfg.db_path)
    except Exception:  # noqa: BLE001 - never stop the dashboard starting
        log.exception("fit worker did not start")

def _fk_queue(request) -> bool:
    try:
        return bool(cfg.flockara_shared_secret and flockara.viewer_flag("application_queue", request))
    except Exception:  # noqa: BLE001 - a fragment rendered without a request just shows no button
        return False


templates.env.globals["fk_queue"] = _fk_queue


def _fk_workspace(request) -> bool:
    try:
        return bool(cfg.flockara_shared_secret and flockara.viewer_flag("unified_identity", request))
    except Exception:  # noqa: BLE001
        return False


templates.env.globals["fk_workspace"] = _fk_workspace
# The "Also show similar job titles" option, only when the model can run.
templates.env.globals["similar_ok"] = semantic.available
templates.env.globals["flockara_origin"] = cfg.flockara_origin

# Candidate-side fit check. Entirely additive: its own /fit routes, its own
# fit_* tables (created by matching.persistence, not schema.sql), and its own
# background worker. Nothing here changes scraping, ingestion, or the /jobs
# keyword search. See job_portal/matching/.
app.include_router(fit_router)

# Flockara unified identity: "Continue with Flockara", account linking and the
# back channel. Inert (404) until FLOCKARA_SHARED_SECRET is set and the
# unified_identity flag is on; the legacy login never depends on it.
app.include_router(flockara_web.make_router(lambda: get_conn(), sessions, cfg, templates))


@app.get("/service-worker.js")
async def service_worker():
    """Served from the root (not /static/) so its default max scope covers
    the whole origin - a service worker's own scope can never exceed the
    directory it's served from. The Service-Worker-Allowed header widens it
    explicitly too, since this app is a single-page origin already at
    scope '/', but some browsers are stricter than others about inferring
    scope from the request path alone."""
    return FileResponse(
        HERE / "static" / "service-worker.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


# Mirrors tailorbird-web's own fix for the same real bug: a phone that had
# already installed the PWA kept showing a broken icon even after the file
# on disk was corrected, because the manifest and apple-touch-icon both
# referenced icon URLs with no version at all - neither the browser's HTTP
# cache nor Android's WebAPK cache had any signal that anything changed.
# Appending this to every icon reference means a future icon change gets a
# genuinely new URL, not just new bytes at the same old one.
ICONS_VERSION = str(int(max(
    (p.stat().st_mtime for p in (HERE / "static" / "icons").glob("*.png")), default=0
)))
templates.env.globals["icons_version"] = ICONS_VERSION


def _asset_version(name: str) -> str:
    """Cache buster for a file under static/, from its modification time. Replaces
    hand bumped ?v=24 style numbers, which were easy to forget (a stale v leaves
    returning visitors on yesterday's CSS until their cache expires). One stat
    per reference, which is nothing next to rendering the page."""
    try:
        return str(int((HERE / "static" / name).stat().st_mtime))
    except OSError:
        return "0"


templates.env.globals["asset_v"] = _asset_version
# Work authorization tags on a job (workauth.py); tolerant of a row without the column.
templates.env.globals["wa_labels"] = lambda flags: workauth.labels(flags or 0)

# Browsers, bookmark bars, iOS home screens and search engines ask for these fixed
# root paths whatever the page declares. /favicon.ico used to 404 and
# /apple-touch-icon.png redirected to the sign in page, so Safari (which ignores
# SVG favicons) and old bookmarks kept an out of date icon after the mark changed.
_ROOT_ICONS = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("icons/apple-touch-icon.png", "image/png"),
}


def _root_icon(path: str):
    filename, media_type = _ROOT_ICONS[path]
    return FileResponse(HERE / "static" / filename, media_type=media_type,
                        headers={"Cache-Control": "public, max-age=86400"})


for _icon_path in _ROOT_ICONS:
    app.add_api_route(_icon_path, (lambda p: (lambda: _root_icon(p)))(_icon_path),
                      methods=["GET", "HEAD"], include_in_schema=False)


@app.get("/robots.txt")
async def robots():
    """Public so crawlers get a real file instead of a redirect to the sign in
    page (which Lighthouse and search engines read as an invalid robots.txt).
    The landing page is indexable; everything behind sign in is not."""
    body = "User-agent: *\nAllow: /$\nDisallow: /jobs\nDisallow: /account\nDisallow: /downloads\nDisallow: /fit\nDisallow: /admin\n"
    return Response(body, media_type="text/plain")


@app.get("/manifest.webmanifest")
async def manifest():
    data = json.loads((HERE / "static" / "manifest.webmanifest").read_text())
    for icon in data.get("icons", []):
        icon["src"] = f"{icon['src']}?v={ICONS_VERSION}"
    return JSONResponse(data, media_type="application/manifest+json")


def _fmt_locations(raw: str | None) -> str:
    try:
        values = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return ""
    if not isinstance(values, list):
        return ""
    shown = [str(v) for v in values[:3] if v]
    extra = len(values) - len(shown)
    return ", ".join(shown) + (f" +{extra}" if extra > 0 else "")


def _fmt_ago(iso: str | None) -> str:
    """Relative age, which is what matters when triaging a job list - an exact
    timestamp says much less than 'posted 2 days ago'."""
    if not iso:
        return "date unknown"
    try:
        stamp = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)[:10]
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - stamp).days
    if days < 0:
        return "just posted"
    if days == 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 30:
        return f"{days}d ago"
    if days < 365:
        return f"{days // 30}mo ago"
    return f"{days // 365}y ago"


_EASTERN = ZoneInfo("America/New_York")


def _fmt_eastern(iso: str | None) -> str:
    """Every timestamp is stored and computed in UTC (see util.utcnow) - this
    is purely a display conversion for the one place an absolute clock time is
    shown (the header's "last sync"). ZoneInfo tracks the US DST rules, so this
    reads EDT in summer and EST in winter without ever needing to change."""
    if not iso:
        return "unknown"
    try:
        stamp = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(_EASTERN).strftime("%Y-%m-%d %H:%M %Z")


def _fmt_updated(iso: str | None) -> str:
    """Hour level relative age for the landing page's data freshness line.
    Unlike _fmt_ago (day granularity, right for a job's posted date) this is
    about how recently the whole store was refreshed, where "today" would hide
    the difference between 20 minutes and 20 hours."""
    if not iso:
        return "Update time unavailable"
    try:
        stamp = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "Update time unavailable"
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    minutes = int((datetime.now(timezone.utc) - stamp).total_seconds() // 60)
    if minutes < 0:
        return "Updated just now"
    if minutes < 60:
        return "Updated less than an hour ago"
    hours = minutes // 60
    if hours < 48:
        return f"Updated {hours} hour{'s' if hours != 1 else ''} ago"
    return f"Updated {hours // 24} days ago"


templates.env.filters["locs"] = _fmt_locations
templates.env.filters["updated"] = _fmt_updated
templates.env.filters["ago"] = _fmt_ago
templates.env.filters["eastern"] = _fmt_eastern


def get_conn() -> sqlite3.Connection:
    """A fresh connection per request. SQLite connections are cheap to open and
    must not be shared across threads, and WAL lets these reads run happily
    alongside a refresh writing in the background."""
    return db.connect(cfg.db_path)


def _pending_request_count() -> int:
    """Live count of self-serve signups still awaiting review, for the alert
    badge on the Requests nav link. Called from _nav.html only inside the
    `session.is_admin` guard, so a regular user never triggers this query."""
    conn = get_conn()
    try:
        return account_requests.count_pending(conn)
    except Exception:  # noqa: BLE001 - a nav badge must never break page render
        return 0
    finally:
        conn.close()


templates.env.globals["pending_request_count"] = _pending_request_count

# The /fit pages render through their own Jinja2Templates (matching/web.py) but
# include the same _nav.html, so every global the nav reads must exist there too.
# A global added here and not there made GET /fit a 500 ('fk_workspace' is
# undefined). Copy whatever that environment does not already define.
from .matching import web as _fit_web  # noqa: E402

for _name, _value in templates.env.globals.items():
    _fit_web.templates.env.globals.setdefault(_name, _value)


# --- background refresh -------------------------------------------------

class Refresh:
    """Guards the one write path. A refresh is a full board sweep taking
    minutes, so it runs off-thread and reports progress rather than blocking a
    request; the lock makes a double-click a no-op instead of two sweeps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.started_at: float | None = None
        self.done = 0
        self.total = 0
        self.current = ""
        self.result: dict | None = None
        self.error: str | None = None

    def snapshot(self) -> dict:
        elapsed = int(time.time() - self.started_at) if self.started_at else 0
        return {
            "running": self.running,
            "done": self.done,
            "total": self.total,
            "current": self.current,
            "elapsed": elapsed,
            "result": self.result,
            "error": self.error,
        }

    def start(self, ats: str | None = None) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        self.running = True
        self.started_at = time.time()
        self.done = self.total = 0
        self.current = "starting"
        self.result = self.error = None
        try:
            threading.Thread(target=self._run, args=(ats,), daemon=True).start()
        except Exception:
            # If the thread never starts, _run's finally never runs either -
            # release here or the button is dead for the rest of the process.
            self.running = False
            self._lock.release()
            raise
        return True

    def _run(self, ats: str | None) -> None:
        conn = db.connect(cfg.db_path)
        try:
            def progress(done: int, total: int, label: str) -> None:
                self.done, self.total, self.current = done, total, label

            self.result = run_sync(cfg, conn, log, ats=ats, on_board=progress)
        except Exception as exc:  # noqa: BLE001 - surfaced to the page, not swallowed
            self.error = repr(exc)
            log.exception("dashboard refresh failed")
        finally:
            conn.close()
            self.running = False
            self.current = ""
            self._lock.release()


refresh = Refresh()


# --- helpers -------------------------------------------------------------

def _checked(value: str | None) -> bool:
    return value in ("1", "true", "on", "yes")


def _filters_from_form(form) -> Filters:
    def one(name: str, default: str = "") -> str:
        return (form.get(name) or default).strip()

    days_raw = one("posted_within_days")
    try:
        days = int(days_raw) if days_raw else None
    except ValueError:
        days = None

    try:
        limit = int(one("limit", "200"))
    except ValueError:
        limit = 200

    try:
        min_salary = int(re.sub(r"[^0-9]", "", one("min_salary")) or 0) or None
    except ValueError:
        min_salary = None

    return Filters(
        query=one("query"),
        title_only=_checked(form.get("title_only")),
        exclude=one("exclude"),
        exclude_company=one("exclude_company"),
        seniority=[v for v in form.getlist("seniority") if v],
        department=one("department"),
        min_salary=min_salary,
        sort=one("sort", "relevance"),
        location=[v for v in form.getlist("location") if v.strip()],
        country=one("country"),
        company=one("company"),
        ats=[v for v in form.getlist("ats") if v],
        workplace=[v for v in form.getlist("workplace") if v],
        employment_type=one("employment_type"),
        posted_within_days=days,
        with_compensation=_checked(form.get("with_compensation")),
        include_closed=_checked(form.get("include_closed")),
        wa_citizen=_choice(one("wa_citizen")),
        wa_clearance=_choice(one("wa_clearance")),
        wa_sponsor=_choice(one("wa_sponsor")),
        wa_everify="only" if one("wa_everify") == "only" else "",
        limit=limit,
    )


def _choice(value: str) -> str:
    return value if value in ("hide", "only") else ""


@dataclass
class Unscored:
    """Stand-in with the same shape as search.Scored, so the template does not
    need two code paths for "resume loaded" and "not"."""
    row: sqlite3.Row
    score: int | None = None
    band: str = ""
    matched: list = field(default_factory=list)
    missing: list = field(default_factory=list)


# What the results summary says when a resume is loaded - has to match
# whatever _resort_scored() actually did with `filters.sort` (see
# search.py), not always claim "ranked by resume fit" the way the old,
# sort-ignoring code did regardless of what was picked.
_SORT_SUMMARY = {
    "relevance": "ranked by keyword relevance to your resume (closest overlap here = 100; not a fit verdict)",
    "newest": "sorted by newest first &middot; keyword relevance shown for reference",
    "oldest": "sorted by oldest first &middot; keyword relevance shown for reference",
    "salary": "sorted by highest pay &middot; keyword relevance shown for reference",
    "company": "sorted by company &middot; keyword relevance shown for reference",
}


def _render_results(request: Request, form) -> HTMLResponse:
    filters = _filters_from_form(form)
    if _checked(form.get("hide_seen")):
        filters.hide_seen_by = request.state.session["slug"]
    resume_text = (form.get("resume_text") or "").strip()
    conn = get_conn()
    try:
        # The true count, not len(rows) below - both `rows` and the resume
        # scoring pool are capped well under this once a search matches more.
        # Similar job titles by meaning (semantic.py), only for typed keywords and
        # only when asked; they widen the match, every filter still applies.
        similar: set[str] = set()
        if filters.query and _checked(form.get("similar")):
            similar = set(semantic.similar_titles(conn, semantic.query_text(filters.query)))
            if similar:
                filters = replace(filters, similar_titles=tuple(sorted(similar)))
        total = search_count(conn, filters)
        if resume_text:
            # A wide pool to actually search, independent of "Max results"
            # (filters.limit) - that stays what gets DISPLAYED, not what's
            # considered for fit. See RESUME_SCORE_POOL_LIMIT's own comment:
            # scoring the ~600 postings a plain, unfiltered search used to
            # fetch meant a broad resume search only ever compared against
            # whichever 600 postings happened to be newest, never the ones
            # a long, wide-ranging resume would actually fit best.
            # Resume driven retrieval (2026-09-24). With keywords, the person's
            # words decide what matches and the resume only ranks them. Without
            # keywords the pool used to be the newest RESUME_SCORE_POOL_LIMIT
            # postings, so a good match that was a few weeks old was invisible;
            # now the resume itself picks the candidates and they are scored the
            # same way afterwards.
            pool = []
            if not filters.query:
                expr = search_mod.resume_match_expr(conn, resume_text)
                if expr:
                    pool = search(conn, replace(filters, resume_match=expr), limit=RESUME_SCORE_POOL_LIMIT)
            if not pool:
                pool = search(conn, filters, limit=RESUME_SCORE_POOL_LIMIT)
            scored = score_against_resume(conn, pool, resume_text, sort=filters.sort)
            if filters.sort == "relevance" and flockara_web.fit_intelligence_on(cfg, request):
                # Fit aware ranking (matching/rerank.py): unrelated professions and
                # far off seniority sink, still visible. Behind the flag.
                scored = fit_rerank.rerank(scored, resume_text, _prefs(form))
            items = scored[: filters.limit]
            low_confidence = bool(items) and items[0].similarity < LOW_CONFIDENCE_SIMILARITY
        else:
            items = [Unscored(row=r) for r in search(conn, filters)]
            low_confidence = False
        shown = len(items)
        downloaded_ids = downloads.downloaded_ids(
            conn, request.state.session["slug"], [item.row["id"] for item in items]
        )
        fit_top, ai_top, ai_poll = _fit_for_results(request, conn, resume_text, items, form)
        similar_only = search_mod.similar_only(conn, replace(filters, similar_titles=()),
                                               [item.row["id"] for item in items], similar) if similar else set()
        if similar_only:
            items = search_mod.cap_similar(items, similar_only, key=lambda item: item.row["id"])
            shown = len(items)
        return templates.TemplateResponse(
            request,
            "_results.html",
            {
                "items": items,
                "scored": bool(resume_text),
                "sort_summary": _SORT_SUMMARY.get(filters.sort, _SORT_SUMMARY["relevance"]),
                "low_confidence": low_confidence,
                "total": total,
                "shown": shown,
                "capped": shown < total,
                "downloaded_ids": downloaded_ids,
                "fk_status": flockara.job_statuses(conn, request.state.session["slug"], [item.row["id"] for item in items]),
                "fk_labels": flockara.JOB_STATUSES,
                "fit_top": fit_top,
                "ai_top": ai_top,
                "ai_poll": ai_poll,
                "fit_top_n": cfg.fit_inline_top_n,
                "similar_only": similar_only,
                "fit_state": fit_bridge.account_state(conn, request.state.session["slug"]) if ai_poll or fit_top else None,
            },
        )
    finally:
        conn.close()


# --- canonical fit and Flockara's AI review on results and in the drawer -------------------------
#
# Search itself is unchanged: SQL filters, then TF-IDF ranking, answered at once.
# After ranking, the first cfg.fit_inline_top_n shown results also get the
# canonical requirement check (matching/canonical.py, local rules, cached), and
# the pairs are offered to Flockara for an AI review on a background thread.
# Flockara decides which are worth a model call; the page learns the outcome by
# polling /fit/ai-status. Nothing here waits on Flockara, and with the
# fit_intelligence flag off none of it runs.

FIT_LABELS = {"good_fit": "Good fit", "stretch": "Stretch", "not_fit": "Not a fit", "needs_review": "Needs review",
              "needs_clarification": "Needs review"}
templates.env.globals["fit_labels"] = FIT_LABELS
# Plain definitions for every label a result can carry, shown as hover text on
# the chips and in the "What these labels mean" list above the results (hover
# does not exist on a phone). Owner request, 2026-09-30.
FIT_TERMS = {
    "keywords": ("Keywords (0 to 100)", "How much of this job's wording your resume shares, compared with the other "
                 "results on this page (the closest one is 100). A ranking signal, not a verdict."),
    "preliminary": ("Preliminary fit", "A free, instant read by the fit engine: your resume against the job's "
                    "requirements, line of work and seniority. Not checked by the model."),
    "verified": ("Verified fit", "The model checked the preliminary fit against your resume and corrected it where "
                 "needed. Done for the top results of a search and any job you open, charged a few cents to your "
                 "own key, once per job and resume version."),
    "good_fit": ("Good fit", "Most of the stated requirements are shown in your resume, in the same line of work."),
    "needs_review": ("Needs review", "Not enough to judge, or something important (a degree, clearance or "
                     "credential) is unconfirmed. Read the posting before deciding."),
    "stretch": ("Stretch", "Possible, with gaps: some requirements are not shown in your resume, or the role is "
                "next to your line of work rather than in it."),
    "not_fit": ("Not a fit", "A hard conflict, such as a required clearance, citizenship or level of experience "
                "your resume does not show."),
}
FIT_TERMS["needs_clarification"] = FIT_TERMS["needs_review"]
templates.env.globals["fit_terms"] = FIT_TERMS
templates.env.globals["fit_intel"] = lambda request: flockara_web.fit_intelligence_on(cfg, request)
# What each Flockara verification state means to the person, shown as a banner
# above the results and on the drawer. Search itself always works.
FIT_STATE_TEXT = {
    "key_locked": "Verification is paused: your Tailorbird API key is locked. Showing preliminary fit only.",
    "daily_cap_reached": "Verification is paused for today: your daily verification budget is used. Showing preliminary fit only.",
    "globally_capped": "Verification is paused for today across Flockara. Showing preliminary fit only.",
    "provider_unavailable": "Verification is paused: the AI provider is not responding. Showing preliminary fit only.",
    "disabled": "Automatic verification is off. Showing preliminary fit only; turn it on in Tailorbird.",
    "degraded": "Verification is running slowly or partly failing. Some results show preliminary fit only.",
    "not_linked": "Connect a Flockara account to verify fits. Showing preliminary fit only.",
}
templates.env.globals["fit_state_text"] = FIT_STATE_TEXT

_PREF_KEYS = ("work_authorization", "sponsorship_required", "relocation", "remote_preference", "city", "country")


def _prefs(form) -> dict | None:
    """Candidate preferences that rode in with a Tailorbird resume (hidden field)."""
    try:
        raw = json.loads(form.get("fk_prefs") or "{}")
    except ValueError:
        return None
    return {k: str(raw[k])[:120] for k in _PREF_KEYS if isinstance(raw, dict) and raw.get(k) not in (None, "")} or None


def _rv(resume_text: str, prefs: dict | None) -> str:
    return fit_engine.index_for(resume_text, prefs)["index_version"]


def _fit_for_results(request: Request, conn, resume_text: str, items, form=None) -> tuple[dict, dict, bool]:
    """What is already known, instantly: preliminary fits and verification states
    for pairs already assessed. Everything else (assessing the rest of the top N,
    offering the pairs to Flockara) happens on a background thread, and the page's
    poll fills the chips in. Search never waits on any of it."""
    if not resume_text or not flockara_web.fit_intelligence_on(cfg, request):
        return {}, {}, False
    try:
        slug = request.state.session["slug"]
        prefs = _prefs(form) if form is not None else None
        rows = [item.row for item in items][: cfg.fit_inline_top_n]
        if not rows:
            return {}, {}, False
        fit_top = fit_bridge.assess_top(conn, resume_text, rows, cfg.fit_inline_top_n, cached_only=True, preferences=prefs)
        rv = _rv(resume_text, prefs)
        keys = {pid: f["job"]["content_hash"] for pid, f in fit_top.items()}
        ai_top = fit_bridge.enrichment_for(conn, slug, rv, keys)
        rank = {int(r["id"]): i + 1 for i, r in enumerate(rows)}
        relative = {int(item.row["id"]): getattr(item, "score", None) for item in items}
        settled = {pid for pid, a in ai_top.items() if a["status"] in ("completed", "pending")}
        started = len(settled) < len(rows)
        if started:
            start_fit_background(slug, resume_text, rv, [int(r["id"]) for r in rows], rank, relative, prefs)
        return fit_top, ai_top, started or any(a["status"] == "pending" for a in ai_top.values())
    except Exception:  # noqa: BLE001 - an extra never costs the person their search results
        log.exception("fit on results failed")
        return {}, {}, False


_IN_FLIGHT: dict[tuple[str, str], int] = {}      # (user, resume version) -> background offers running
_IN_FLIGHT_LOCK = threading.Lock()


def _fit_background(slug, resume_text, rv, ids, rank, relative, prefs=None) -> None:
    """Assess the top N (filling the cache the poll reads), then offer the pairs
    not yet verified to Flockara, which verifies only its configured top few.
    Own connection; never raises. While it runs, the poll reports the list as
    pending, so a page never stops polling before the offer is recorded."""
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT[(slug, rv)] = _IN_FLIGHT.get((slug, rv), 0) + 1
    conn = get_conn()
    try:
        rows = conn.execute(f"SELECT id FROM postings WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        order = {pid: i for i, pid in enumerate(ids)}
        rows = sorted(rows, key=lambda r: order[r["id"]])
        fits = fit_bridge.assess_top(conn, resume_text, rows, len(rows), preferences=prefs)
        ai = fit_bridge.enrichment_for(conn, slug, rv, {pid: f["job"]["content_hash"] for pid, f in fits.items()})
        # Everything not already answered for good is offered again: "off" is the
        # account's state at the time (cap, key, flag) and "ineligible" the job's
        # rank in that search, and either can change. Flockara answers at once and
        # dedupes anything already queued, so this costs no model call.
        todo = [pid for pid in fits if pid not in ai or ai[pid]["status"] not in ("completed", "pending")]
        if todo:
            _offer_for_review(conn, slug, "search", resume_text, rv, todo, fits, rank, relative, prefs)
    except Exception:  # noqa: BLE001
        log.exception("background fit failed")
    finally:
        conn.close()
        with _IN_FLIGHT_LOCK:
            left = _IN_FLIGHT.get((slug, rv), 1) - 1
            if left > 0:
                _IN_FLIGHT[(slug, rv)] = left
            else:
                _IN_FLIGHT.pop((slug, rv), None)


def start_fit_background(*args) -> None:
    threading.Thread(target=_fit_background, args=args, daemon=True, name="fit-top").start()


def _offer_for_review(conn, slug, trigger, resume_text, rv, ids, fits, rank, relative=None, prefs=None) -> None:
    candidates = []
    for pid in ids:
        f = fits.get(pid)
        if f is None:
            continue
        candidates.append({"posting_id": pid, "job_hash": f["job"]["content_hash"], "title": f["job"].get("title") or "",
                           "rank": rank.get(pid), "relative_score": (relative or {}).get(pid),
                           "preliminary": {"verdict": f["preliminary"]["verdict"], "score": f["preliminary"]["score"],
                                           "confidence": f["preliminary"]["confidence"],
                                           "possible_conflicts": len(f.get("possible_conflicts") or [])}})
    if candidates:
        if trigger == "search":           # already on the background thread
            flockara_web.send_ai_review(cfg, get_conn, slug, trigger, resume_text, rv, candidates, prefs)
        else:
            flockara_web.start_ai_review(cfg, get_conn, slug, trigger, resume_text, rv, candidates, prefs)


# facet_counts() and country_options() dedupe ~75K postings with a window
# function, about half a second each, and the answer only changes when the daily
# sync or purge runs. Uncached they made every dashboard and landing page view
# pay that (a regression from deduplicating them on 2026-09-19, caught while
# timing the landing page), so both are held for a few minutes.
#
# location_options() was left out and became the slowest of the three: it
# flattens every open posting's locations, 1.1 s per /jobs view at 387K open
# postings (2026-09-30, after discovery doubled the store). It is cached too,
# and an expired entry is now served as is while one background thread
# recomputes it, so no page view waits on a recompute except the very first
# after a restart, which the startup warm-up below normally absorbs.
_FACET_TTL_SECONDS = 600
_facet_cache: dict[str, tuple[float, object]] = {}
_facet_refreshing: set[str] = set()
_facet_lock = threading.Lock()


def _refresh_facet(key: str, compute) -> None:
    try:
        conn = get_conn()
        try:
            value = compute(conn)
        finally:
            conn.close()
        with _facet_lock:
            _facet_cache[key] = (time.monotonic(), value)
    except Exception:  # noqa: BLE001 - the stale value keeps serving
        log.exception("refreshing %s failed", key)
    finally:
        with _facet_lock:
            _facet_refreshing.discard(key)


def _cached(key: str, compute, conn):
    now = time.monotonic()
    with _facet_lock:
        hit = _facet_cache.get(key)
        if hit and now - hit[0] >= _FACET_TTL_SECONDS and key not in _facet_refreshing:
            _facet_refreshing.add(key)
            threading.Thread(target=_refresh_facet, args=(key, compute), daemon=True,
                             name=f"facet-{key}").start()
    if hit:
        return hit[1]
    value = compute(conn)
    with _facet_lock:
        _facet_cache[key] = (time.monotonic(), value)
    return value


def _cached_facets(conn):
    return _cached("facets", facet_counts, conn)


def _cached_countries(conn):
    return _cached("countries", country_options, conn)


def _cached_locations(conn):
    return _cached("locations", location_options, conn)


@app.on_event("startup")
def _warm_facets() -> None:
    """Fill the three caches in the background so the first visitor after a
    restart does not wait about 2 seconds for them."""
    def warm():
        for key, compute in (("locations", location_options), ("facets", facet_counts),
                             ("countries", country_options)):
            with _facet_lock:
                if key in _facet_cache or key in _facet_refreshing:
                    continue
                _facet_refreshing.add(key)
            _refresh_facet(key, compute)
    threading.Thread(target=warm, daemon=True, name="facet-warm").start()


# --- routes --------------------------------------------------------------

def _landing(request: Request, *, error: str | None = None, notice: str | None = None,
             identifier: str = "", status: int = 200):
    conn = get_conn()
    try:
        facets = _cached_facets(conn)
        stats = {
            # Deduplicated, the same number the dashboard header shows.
            "open": facets["open"],
            "companies": facets["companies"],
            "boards": conn.execute(
                "SELECT COUNT(*) c FROM boards WHERE active=1").fetchone()["c"],
            "platforms": conn.execute(
                "SELECT COUNT(DISTINCT ats) c FROM boards WHERE active=1").fetchone()["c"],
        }
        # Same "a real full sweep finished" test health.py's sync check uses,
        # so a single board debug run cannot make the landing page claim the
        # whole store is fresh.
        swept = conn.execute(
            "SELECT finished_at FROM runs WHERE kind='sync' AND finished_at IS NOT NULL"
            " AND boards_total >= ? ORDER BY id DESC LIMIT 1",
            (SYNC_FULL_SWEEP_MIN_BOARDS,),
        ).fetchone()
        stats["last_sync"] = swept["finished_at"] if swept else None
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "landing.html",
        {
            "stats": stats, "error": error, "notice": notice, "identifier": identifier,
            "next_url": request.query_params.get("next", ""),
            "retention_days": cfg.retention_days,
            "max_posting_age_days": cfg.max_posting_age_days,
            "flockara_sso": bool(cfg.flockara_shared_secret) and flockara.unified_identity_enabled(request.cookies),
            "flockara_origin": cfg.flockara_origin,
        },
        status_code=status,
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    """Public intro page. Someone already signed in goes straight to the jobs."""
    conn = get_conn()
    try:
        session = sessions.read(request, conn)
    finally:
        conn.close()
    if session is not None:
        return RedirectResponse(_safe_next(request.query_params.get("next")), status_code=303)
    return _landing(request, notice=request.query_params.get("notice"))


# A same-site path only: '//host' and '/\\host' both leave the site, so an
# unchecked ?next= on / was an open redirect for anyone already signed in.
_safe_next = flockara.safe_next


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    """The sign in form lives on the landing page. A bookmarked or typed /login
    used to answer 405 with a bare JSON body."""
    nxt = request.query_params.get("next")
    return RedirectResponse("/?next=" + quote(_safe_next(nxt)) if nxt else "/", status_code=303)


@app.get("/help", response_class=HTMLResponse)
def help_page(request: Request):
    """Public - no chatbot for this app (unlike tailorbird-web's), just a
    plain static page of real answers. Reads the session only to decide
    which header to render (signed-in nav vs. the pre-login one), same as
    index() - it's in PUBLIC_PREFIXES so require_session never enforces one."""
    conn = get_conn()
    try:
        session = sessions.read(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "help.html", {
        "session": session,
        "retention_days": cfg.retention_days,
        "max_posting_age_days": cfg.max_posting_age_days,
        "contact": cfg.contact,
    })


@app.post("/login")
def login(request: Request, identifier: str = Form(""), password: str = Form(""),
          next: str = Form("")):
    conn = get_conn()
    try:
        account = accounts.verify(conn, identifier, password)
        if account is None:
            # One message for both "no such user" and "wrong password" - saying
            # which would confirm whether an account exists.
            return _landing(
                request, error="That username or password is not right.",
                identifier=identifier, status=401,
            )
        accounts.note_login(conn, account["slug"])
    finally:
        conn.close()
    target = _safe_next(next)
    response = RedirectResponse(target, status_code=303)
    sessions.issue(response, account["slug"], account["auth_version"])
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/", status_code=303)
    sessions.clear(response)
    return response


def _setup_link(request: Request, token: str) -> str:
    """Absolute URL for a one-time set-password link. Prefers
    JOBPORTAL_PUBLIC_BASE_URL so links in emails carry the real https origin
    rather than the http:// the app sees behind the tunnel."""
    base = cfg.public_base_url or str(request.base_url).rstrip("/")
    return f"{base}/set-password?token={quote(token)}"


@app.get("/set-password", response_class=HTMLResponse)
def set_password_page(request: Request):
    token = request.query_params.get("token", "")
    conn = get_conn()
    try:
        info = setup_tokens.peek(conn, token)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "set_password.html",
        {"token": token, "valid": info is not None,
         "purpose": info["purpose"] if info else None,
         "error": request.query_params.get("error")},
        status_code=200 if info else 410,
    )


@app.post("/set-password")
def set_password_submit(
    request: Request, token: str = Form(""),
    new_password: str = Form(""), confirm: str = Form(""),
):
    def back(msg: str):
        return RedirectResponse(
            f"/set-password?token={quote(token)}&error={quote(msg)}", status_code=303
        )

    if len(new_password) < 8:
        return back("Password must be at least 8 characters.")
    if new_password != confirm:
        return back("The two passwords do not match.")
    conn = get_conn()
    try:
        claim = setup_tokens.consume(conn, token)
        if claim is None:
            return back("This link has expired or was already used. Ask an admin for a new one.")
        try:
            accounts.set_password(conn, claim["user_slug"], new_password)
        except accounts.AccountError as exc:
            return back(str(exc))
    finally:
        conn.close()
    return RedirectResponse(
        "/?notice=" + quote("Password set. You can sign in now."), status_code=303
    )


@app.get("/create-account", response_class=HTMLResponse)
def create_account_page(request: Request):
    """Public - the landing page's sign-in card links here for anyone without
    an account yet. No login, no database write on this GET."""
    return templates.TemplateResponse(request, "create_account.html", {"sent": False})


@app.post("/create-account")
def create_account_submit(
    request: Request, username: str = Form(""), email: str = Form(""),
    label: str = Form(""), note: str = Form(""),
):
    username, email = username.strip(), email.strip()
    label, note = label.strip(), note.strip()
    if not username:
        error = "Enter a username."
    elif not _EMAIL_RE.match(email):
        error = "Enter a valid email address."
    else:
        error = None
    if error:
        return templates.TemplateResponse(request, "create_account.html", {
            "sent": False, "error": error,
            "form_username": username, "form_email": email,
            "form_label": label, "form_note": note,
        })
    conn = get_conn()
    try:
        try:
            account_requests.create(conn, username, email, label, note)
        except account_requests.AccountRequestError as exc:
            return templates.TemplateResponse(request, "create_account.html", {
                "sent": False, "error": str(exc),
                "form_username": username, "form_email": email,
                "form_label": label, "form_note": note,
            })
        admin_recipients = accounts.admin_emails(conn) or ([cfg.contact] if cfg.contact else [])
    finally:
        conn.close()
    if mailer.is_configured(cfg):
        try:
            mailer.send_soon(
                cfg, email, "We received your Job Portal account request",
                f"Hi {label or username},\n\n"
                f"Your request for a Job Portal account has been received. An admin will "
                f"review it and get back to you at this address once it's been approved "
                f"or if they need anything else.",
            )
        except Exception:
            pass  # the request is queued either way; a failed notice shouldn't block that
        # Tell the admins there's something to review.
        try:
            review_url = str(request.url_for("admin_requests_page"))
        except Exception:
            review_url = "/admin/requests"
        for admin_email in admin_recipients:
            try:
                mailer.send_soon(
                    cfg, admin_email, "New Job Portal account request",
                    f"A new Job Portal account request is waiting for review.\n\n"
                    f"Name:     {label or '(not given)'}\n"
                    f"Username: {username}\n"
                    f"Email:    {email}\n"
                    f"Note:     {note or '(none)'}\n\n"
                    f"Review it: {review_url}",
                )
            except Exception:
                pass  # a failed notice must never block the request being queued
    return templates.TemplateResponse(request, "create_account.html", {"sent": True})


@app.get("/jobs", response_class=HTMLResponse)
def dashboard(request: Request):
    conn = get_conn()
    try:
        facets = _cached_facets(conn)
        locations = _cached_locations(conn)
        countries = _cached_countries(conn)
        last = conn.execute(
            "SELECT started_at, finished_at, postings_new, postings_closed"
            " FROM runs WHERE kind='sync' AND finished_at IS NOT NULL"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "facets": facets,
            "locations": locations,
            "countries": countries,
            "last_sync": last,
            "version": __version__,
            "session": request.state.session,
            "retention_days": cfg.retention_days,
            "max_posting_age_days": cfg.max_posting_age_days,
            "max_selection": MAX_SELECTION,
        },
    )


@app.post("/search", response_class=HTMLResponse)
async def do_search(request: Request):
    return _render_results(request, await request.form())


@app.post("/resume/flockara", response_class=HTMLResponse)
def flockara_resume_list(request: Request):
    """The person's Tailorbird resumes as buttons, fetched only when asked."""
    if not flockara_web.fit_intelligence_on(cfg, request):
        return HTMLResponse("")
    found = flockara_web.fetch_flockara_resumes(cfg, request.state.session["slug"])
    return templates.TemplateResponse(request, "_flockara_resumes.html", {"resumes": found})


@app.post("/resume", response_class=HTMLResponse)
async def upload_resume(request: Request, file: UploadFile | None = None, pasted: str = Form(""),
                        flockara_resume: str = Form("")):
    text, error, from_flockara = "", None, None
    if flockara_resume and flockara_web.fit_intelligence_on(cfg, request):
        from .matching.profile import profile_text
        found = flockara_web.fetch_flockara_resumes(cfg, request.state.session["slug"]) or []
        pick = next((r for r in found if r.get("slug") == flockara_resume), None)
        if pick is None:
            error = "That Tailorbird resume could not be loaded. Try again, or paste your resume."
        else:
            text = profile_text(pick["resume_json"])
            from_flockara = {"label": pick.get("label"), "preferences": pick.get("preferences") or {}}
    elif file is not None and file.filename:
        try:
            text = extract_text(file.filename, await file.read())
        except ResumeError as exc:
            error = str(exc)
    elif pasted.strip():
        text = pasted.strip()
    else:
        error = "Choose a file or paste your resume text."

    return templates.TemplateResponse(
        request,
        "_resume.html",
        {
            "resume_text": text,
            "candidate": guess_candidate_name(text) if text else "",
            "error": error,
            "words": len(text.split()) if text else 0,
            "from_flockara": from_flockara,
            "fk_prefs_json": json.dumps((from_flockara or {}).get("preferences") or {}),
        },
    )


@app.post("/resume/save-flockara", response_class=HTMLResponse)
async def save_resume_flockara(request: Request, resume_text: str = Form("")):
    """"Save this resume to my Flockara profile": explicit, never automatic."""
    if not flockara_web.fit_intelligence_on(cfg, request) or len(resume_text.strip()) < 40:
        return HTMLResponse("")
    out = flockara_web.save_resume_to_flockara(cfg, request.state.session["slug"], resume_text)
    if out.get("ok"):
        return HTMLResponse(f'<p class="ok">Saved to your Flockara profile as "{html_escape(out.get("label") or "Imported resume")}".</p>')
    return HTMLResponse(f'<p class="error">{html_escape(out.get("message") or "Could not save it.")}</p>')


@app.get("/job/{posting_id}", response_class=HTMLResponse)
def job_detail(request: Request, posting_id: int):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()
        is_downloaded = bool(
            row and downloads.downloaded_ids(conn, request.state.session["slug"], [posting_id])
        )
        fk_st = flockara.job_statuses(conn, request.state.session["slug"], [posting_id])
    finally:
        conn.close()
    if row is None:
        return HTMLResponse("<div class='drawer-body'><p>That posting is no longer stored.</p></div>", status_code=404)
    return templates.TemplateResponse(request, "_detail.html", {
        "job": row, "downloaded": is_downloaded, "fk_labels": flockara.JOB_STATUSES, "fk_status": fk_st})


@app.post("/job/{posting_id}/fit", response_class=HTMLResponse)
async def job_fit_panel(request: Request, posting_id: int):
    """The drawer's "Fit for your resume" panel. Opening a job selects it: its
    verification is requested (Flockara verifies selected jobs on demand)."""
    form = await request.form()
    resume_text = (form.get("resume_text") or "").strip()
    if not resume_text or not flockara_web.fit_intelligence_on(cfg, request):
        return HTMLResponse("")
    slug = request.state.session["slug"]
    prefs = _prefs(form)
    conn = get_conn()
    try:
        row = conn.execute("SELECT id FROM postings WHERE id = ?", (posting_id,)).fetchone()
        if row is None:
            return HTMLResponse("")
        fits = fit_bridge.assess_top(conn, resume_text, [row], 1, preferences=prefs)
        fit = fits.get(posting_id)
        ai = None
        state = fit_bridge.account_state(conn, slug)
        if fit is not None:
            rv = _rv(resume_text, prefs)
            ai = fit_bridge.enrichment_for(conn, slug, rv, {posting_id: fit["job"]["content_hash"]}).get(posting_id)
            polling = form.get("poll") == "1"
            if not polling and (ai is None or ai["status"] not in ("completed", "pending")):
                _offer_for_review(conn, slug, "detail", resume_text, rv, [posting_id], fits, {}, None, prefs)
                ai = {"status": "pending", "reason": None, "payload": None}
            elif ai is None:
                ai = {"status": "pending", "reason": None, "payload": None}
    finally:
        conn.close()
    return templates.TemplateResponse(request, "_fit_panel.html", {"fit": fit, "ai": ai, "posting_id": posting_id,
                                                                   "fit_state": state})


@app.post("/fit/ai-status")
async def fit_ai_status(request: Request):
    """Poll target for the results list: the fit chips for each id, and the
    account's verification state for the banner."""
    form = await request.form()
    resume_text = (form.get("resume_text") or "").strip()
    try:
        ids = [int(v) for v in form.getlist("ids")][:50]
    except ValueError:
        ids = []
    if not resume_text or not ids or not flockara_web.fit_intelligence_on(cfg, request):
        return JSONResponse({"items": {}, "pending": 0, "state": None})
    prefs = _prefs(form)
    conn = get_conn()
    try:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT id FROM postings WHERE id IN ({marks})", ids).fetchall()
        fits = fit_bridge.assess_top(conn, resume_text, rows, len(rows), cached_only=True, preferences=prefs)
        rv = _rv(resume_text, prefs)
        found = fit_bridge.enrichment_for(conn, request.state.session["slug"], rv,
                                          {pid: f["job"]["content_hash"] for pid, f in fits.items()})
        in_flight = bool(_IN_FLIGHT.get((request.state.session["slug"], rv)))
        state = fit_bridge.account_state(conn, request.state.session["slug"])
    finally:
        conn.close()
    chips = templates.env.get_template("_fit_chips.html")
    items = {str(pid): {"status": (found.get(pid) or {}).get("status", "none"),
                        "html": chips.render(cf=fits[pid], a=found.get(pid), fit_labels=FIT_LABELS, fit_terms=FIT_TERMS)}
             for pid in fits}
    pending = (len(rows) - len(fits)) + sum(1 for a in found.values() if a["status"] == "pending") + int(in_flight)
    return JSONResponse({"items": items, "pending": pending,
                         "state": state, "state_text": FIT_STATE_TEXT.get(state or "", "")},
                        headers={"Cache-Control": "no-store"})


@app.post("/downloads/toggle", response_class=HTMLResponse)
def toggle_download(request: Request, posting_id: int = Form(...)):
    conn = get_conn()
    try:
        now_downloaded = downloads.toggle(conn, request.state.session["slug"], posting_id)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "_download_button.html", {"posting_id": posting_id, "downloaded": now_downloaded}
    )


@app.get("/downloads", response_class=HTMLResponse)
def my_downloads(request: Request):
    conn = get_conn()
    try:
        rows = downloads.list_for_user(conn, request.state.session["slug"])
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "downloads.html",
        {"rows": rows, "session": request.state.session, "version": __version__},
    )


@app.post("/export")
async def export(request: Request):
    form = await request.form()
    ids = [int(v) for v in form.getlist("ids") if str(v).isdigit()]
    candidate = (form.get("candidate") or "").strip() or "candidate"
    if not ids:
        return JSONResponse({"error": "No jobs selected."}, status_code=400)

    conn = get_conn()
    try:
        rows = fetch_for_export(conn, ids)
        if rows:
            # A ZIP export is *the* downloaded event this tracks - mark every
            # posting that actually made it into the file.
            downloads.mark(conn, request.state.session["slug"], [r["id"] for r in rows])
    finally:
        conn.close()
    if not rows:
        return JSONResponse({"error": "Those postings are no longer stored."}, status_code=404)

    filename, payload = build_zip(rows, candidate)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/refresh", response_class=HTMLResponse)
def start_refresh(request: Request):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    started = refresh.start()
    return templates.TemplateResponse(
        request, "_refresh.html", {"state": refresh.snapshot(), "rejected": not started}
    )


@app.get("/refresh/status", response_class=HTMLResponse)
def refresh_status(request: Request):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    return templates.TemplateResponse(
        request, "_refresh.html", {"state": refresh.snapshot(), "rejected": False}
    )


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    slug = request.state.session["slug"]
    conn = get_conn()
    try:
        me = accounts.get(conn, slug)
        download_count = conn.execute(
            "SELECT COUNT(*) c FROM downloads WHERE user_slug = ?", (slug,)
        ).fetchone()["c"]
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "account.html",
        {
            "session": request.state.session,
            "username": me["username"] if me else "",
            "email": me["email"] if me else "",
            "last_login_at": me["last_login_at"] if me else None,
            "created_at": me["created_at"] if me else None,
            "download_count": download_count,
            "version": __version__,
            "error": request.query_params.get("error"),
            "ok": request.query_params.get("ok"),
        },
    )


@app.post("/account/profile")
def update_own_profile(request: Request, label: str = Form(""), email: str = Form("")):
    conn = get_conn()
    try:
        try:
            accounts.update_profile(conn, request.state.session["slug"], label, email)
        except accounts.AccountError as exc:
            return RedirectResponse(f"/account?error={quote(str(exc))}", status_code=303)
    finally:
        conn.close()
    return RedirectResponse(f"/account?ok={quote('Profile updated.')}", status_code=303)


@app.post("/account/password")
def update_own_password(
    request: Request, current_password: str = Form(...), new_password: str = Form(...)
):
    conn = get_conn()
    try:
        me = accounts.get(conn, request.state.session["slug"])
        if me is None or accounts.verify(conn, me["username"], current_password) is None:
            return RedirectResponse(
                f"/account?error={quote('Current password is not right.')}", status_code=303
            )
        try:
            accounts.set_password(conn, me["slug"], new_password)
        except accounts.AccountError as exc:
            return RedirectResponse(f"/account?error={quote(str(exc))}", status_code=303)
        fresh = accounts.session_identity(conn, me["slug"])
    finally:
        conn.close()
    # set_password bumped auth_version, which invalidates every cookie issued
    # before now - including this request's. Re-issue one for this device so the
    # user stays signed in here while their other sessions are dropped.
    response = RedirectResponse(
        f"/account?ok={quote('Password changed. Other devices have been signed out.')}",
        status_code=303,
    )
    if fresh is not None:
        sessions.issue(response, me["slug"], fresh["auth_version"])
    return response


def _require_admin(request: Request) -> HTMLResponse | None:
    if not request.state.session.get("is_admin"):
        return HTMLResponse("<p style='padding:2rem'>Admins only.</p>", status_code=403)
    return None


@app.get("/admin/requests", response_class=HTMLResponse)
def admin_requests_page(request: Request):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        pending = account_requests.list_pending(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "admin_requests.html",
        {
            "requests": pending,
            "session": request.state.session,
            "version": __version__,
            "error": request.query_params.get("error"),
            "ok": request.query_params.get("ok"),
            "setup_link": request.query_params.get("setup_link"),
        },
    )


@app.post("/admin/requests/{request_id}/approve")
def admin_request_approve(request: Request, request_id: int):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        req = account_requests.get(conn, request_id)
        try:
            account = account_requests.approve(
                conn, request_id, request.state.session["slug"]
            )
        except account_requests.AccountRequestError as exc:
            return RedirectResponse(f"/admin/requests?error={quote(str(exc))}", status_code=303)
        token = setup_tokens.issue(conn, account["slug"], "setup", cfg.setup_token_ttl_hours)
    finally:
        conn.close()
    link = _setup_link(request, token)
    emailed = False
    if req and req["email"] and mailer.is_configured(cfg):
        try:
            mailer.send_soon(
                cfg, req["email"], "Set up your Job Portal account",
                f"Hi {req['label']},\n\n"
                f"Your Job Portal account ({account['username']}) has been approved.\n"
                f"Set your password using this link (valid for {cfg.setup_token_ttl_hours} hours):\n\n"
                f"{link}\n\n"
                f"After that you can sign in normally.",
            )
            emailed = True
        except Exception:
            pass  # the account and link exist regardless; the admin can relay the link by hand
    msg = "Account created; setup link emailed." if emailed else "Account created. Send them the setup link below."
    return RedirectResponse(
        "/admin/requests?ok=" + quote(msg) + "&setup_link=" + quote(link),
        status_code=303,
    )


@app.post("/admin/requests/{request_id}/reject")
def admin_request_reject(request: Request, request_id: int):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        req = account_requests.get(conn, request_id)
        try:
            account_requests.reject(conn, request_id, request.state.session["slug"])
        except account_requests.AccountRequestError as exc:
            return RedirectResponse(f"/admin/requests?error={quote(str(exc))}", status_code=303)
    finally:
        conn.close()
    if req and mailer.is_configured(cfg):
        try:
            mailer.send_soon(
                cfg, req["email"], "About your Job Portal account request",
                f"Hi {req['label']},\n\n"
                f"Your request for a Job Portal account wasn't approved.\n\n"
                f"If you think this is a mistake, feel free to reach out directly at "
                f"{cfg.contact or 'soma.mamilla@flockara.com'}.",
            )
        except Exception:
            pass
    return RedirectResponse("/admin/requests?ok=" + quote("Request rejected."), status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users_page(request: Request):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        rows = accounts.list_all(conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "admin_users.html",
        {
            "accounts": rows,
            "session": request.state.session,
            "version": __version__,
            "error": request.query_params.get("error"),
            "ok": request.query_params.get("ok"),
            "setup_link": request.query_params.get("setup_link"),
        },
    )


def _issue_setup_and_redirect(request: Request, slug: str, username: str,
                              email: str, purpose: str, done_msg: str):
    """Shared tail of create/reset: mint a one-time link, email it if we can,
    and bounce back to the admin page showing the link (never a password)."""
    conn = get_conn()
    try:
        token = setup_tokens.issue(conn, slug, purpose, cfg.setup_token_ttl_hours)
    finally:
        conn.close()
    link = _setup_link(request, token)
    emailed = False
    if email and mailer.is_configured(cfg):
        try:
            mailer.send_soon(
                cfg, email, "Set your Job Portal password",
                f"Use this link to set the password for your Job Portal account "
                f"({username}). It is valid for {cfg.setup_token_ttl_hours} hours:\n\n"
                f"{link}\n\n"
                f"If you did not expect this, tell an admin.",
            )
            emailed = True
        except Exception:
            pass
    tail = "setup link emailed." if emailed else "send them the setup link below."
    return RedirectResponse(
        "/admin/users?ok=" + quote(f"{done_msg} {tail}") + "&setup_link=" + quote(link),
        status_code=303,
    )


@app.post("/admin/users/create")
def admin_create_user(
    request: Request, username: str = Form(...), label: str = Form(""),
    email: str = Form(""), is_admin: str = Form(""),
):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        try:
            account = accounts.create_pending(
                conn, username, label=label or username, email=email,
                is_admin=_checked(is_admin),
            )
        except accounts.AccountError as exc:
            return RedirectResponse(f"/admin/users?error={quote(str(exc))}", status_code=303)
    finally:
        conn.close()
    return _issue_setup_and_redirect(
        request, account["slug"], account["username"], account["email"], "setup", "Account created;"
    )


@app.post("/admin/users/password")
def admin_reset_password(request: Request, slug: str = Form(...)):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        target = accounts.get(conn, slug)
        if target is None:
            return RedirectResponse(f"/admin/users?error={quote('No such account.')}", status_code=303)
        # Lock the account now: the old password stops working and every
        # existing session for it dies (auth_version bump). The person regains
        # access only through the reset link.
        accounts.scramble_password(conn, slug)
    finally:
        conn.close()
    return _issue_setup_and_redirect(
        request, target["slug"], target["username"], target["email"], "reset", "Account locked;"
    )


@app.post("/admin/users/toggle-admin")
def admin_toggle_admin(request: Request, slug: str = Form(...), is_admin: str = Form(...)):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        try:
            accounts.set_admin(conn, slug, is_admin == "1")
        except accounts.AccountError as exc:
            return RedirectResponse(f"/admin/users?error={quote(str(exc))}", status_code=303)
    finally:
        conn.close()
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/delete")
def admin_delete_user(request: Request, slug: str = Form(...)):
    guard = _require_admin(request)
    if guard is not None:
        return guard
    conn = get_conn()
    try:
        try:
            accounts.delete(conn, slug)
        except accounts.AccountError as exc:
            return RedirectResponse(f"/admin/users?error={quote(str(exc))}", status_code=303)
    finally:
        conn.close()
    return RedirectResponse(f"/admin/users?ok={quote('Deleted.')}", status_code=303)


@app.get("/health")
def health():
    """Real pipeline health, not just "the process is up". `ok`/`version`/
    `open_postings` stay for anything already parsing them; `status` is
    healthy | degraded | critical and drives the HTTP code - 503 on critical
    so an uptime monitor reacts, 200 otherwise. See health.py for the checks."""
    conn = get_conn()
    try:
        report = assess_health(conn, cfg)
    except Exception as exc:  # noqa: BLE001 - /health must always answer
        return JSONResponse(
            {"ok": False, "status": "critical", "version": __version__,
             "error": f"health check failed: {exc!r}"},
            status_code=503,
        )
    finally:
        conn.close()
    return JSONResponse(report, status_code=503 if report["status"] == "critical" else 200)
