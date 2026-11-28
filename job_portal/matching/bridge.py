"""Job Portal's side of the shared fit intelligence with Flockara (Tailorbird).

Job Portal stays the canonical, free, local fit engine. Flockara pulls from it
(the same one-way direction as everything else here: consumers pull, Job Portal
never imports a consumer):

* `fit_request()` answers the signed `POST /flockara/fit` call: a candidate
  profile built from a structured resume, and the canonical fit of that resume
  against up to MAX_JOBS job descriptions, optionally with an AI review merged
  in under `canonical.apply_ai_overrides`'s rules.
* `assess_top()` runs the same canonical assessment inline for the first few
  ranked search results (about 4 ms a pair, cached), so search shows a fit
  verdict without waiting on anything.
* The `fit_ai_enrichment` table is a display copy of Flockara's AI review,
  written from the signed back channel and read by the results and drawer.

No model is ever called from this package.
"""

from __future__ import annotations

import json
import sqlite3
import threading

from ..util import utcnow
from . import canonical, engine_v2, persistence, profile
from .textutil import normalize_ws, resume_version

MAX_JOBS = 25
MAX_JOB_CHARS = 60_000
MAX_RESUME_CHARS = 60_000

_schema_lock = threading.Lock()


def ensure_schema(conn: sqlite3.Connection) -> None:
    """init_schema when the fit tables are missing. Checked against the file
    itself (one sqlite_master lookup), not remembered per process, so a
    database replaced underneath a running process (a restore) still works."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fit_account_state'").fetchone():
        return
    with _schema_lock:
        persistence.init_schema(conn)


# --- the signed API -------------------------------------------------------

class BadRequest(ValueError):
    pass


def fit_request(conn: sqlite3.Connection, data: dict) -> dict:
    """Body: {resume_json | resume_text, preferences?, include_profile?, return_resume_text?,
    jobs: [{ref, title?, job_text | posting_id, job_hash?, verification?}]}.

    Engine v2 (engine_v2.py): every fit carries its preliminary result, and, when
    the job brings a `verification` (structured corrections from Flockara's
    verifier), the final result recomputed from the verified evidence."""
    ensure_schema(conn)
    if not isinstance(data, dict):
        raise BadRequest("body must be an object")
    resume_json = data.get("resume_json")
    prefs = data.get("preferences") if isinstance(data.get("preferences"), dict) else None
    prof = None
    if isinstance(resume_json, dict):
        resume_text = profile.profile_text(resume_json)
        if data.get("include_profile", True):
            prof = profile.build_profile(resume_json, prefs)
    else:
        resume_text = str(data.get("resume_text") or "")
    resume_text = resume_text[:MAX_RESUME_CHARS]
    if not normalize_ws(resume_text):
        raise BadRequest("no resume")
    jobs = data.get("jobs")
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS:
        raise BadRequest(f"jobs must be a list of 1 to {MAX_JOBS}")

    fits = []
    for job in jobs:
        if not isinstance(job, dict):
            raise BadRequest("each job must be an object")
        ref = str(job.get("ref", ""))[:200]
        posting_id = job.get("posting_id")
        job_text = str(job.get("job_text") or "")
        title = str(job.get("title") or "")[:300]
        asked_hash = job.get("job_hash") if isinstance(job.get("job_hash"), str) else None
        # Cache identity follows content, never a caller's label: a posting's own
        # text and content_hash are used only when that posting still has the
        # version the caller names (or no version was named and no text sent).
        # Otherwise the caller's text is assessed under a hash of that text. So
        # the same posting version assessed from search or from tailoring is one
        # cache entry, and a changed posting can never be served an old result.
        job_hash = None
        if posting_id is not None:
            row = conn.execute("SELECT title, description_text, content_hash FROM postings WHERE id = ?",
                               (int(posting_id),)).fetchone()
            if row is not None and row["description_text"] and (asked_hash == row["content_hash"]
                                                                  or (asked_hash is None and not job_text)):
                job_text, job_hash, title = row["description_text"], row["content_hash"], row["title"] or title
            elif not job_text:
                fits.append({"ref": ref, "ok": False, "error": "posting_not_found" if row is None else "posting_changed"})
                continue
        job_text = job_text[:MAX_JOB_CHARS]
        if len(normalize_ws(job_text)) < 50:
            fits.append({"ref": ref, "ok": False, "error": "fit_unavailable", "message": "job description too short"})
            continue
        state, rv, jh = engine_v2.assess_cached(conn, resume_text, job_text, title, preferences=prefs, job_hash=job_hash)
        ver = job.get("verification")
        if isinstance(ver, dict):
            state = engine_v2.merge_verification(state, ver, model=str(ver.get("model") or "")[:80],
                                                 prompt_version=str(ver.get("prompt_version") or "")[:20])
        fit = engine_v2.to_canonical(state, resume_version=rv, job_hash=jh,
                                     posting_id=int(posting_id) if posting_id is not None and job_hash else None)
        if job.get("with_evidence"):
            fit["_verify_input"] = verification_input(state)
        fits.append({"ref": ref, "ok": True, "fit": fit})
    out = {"resume_version": engine_v2.index_for(resume_text, prefs)["index_version"], "profile": prof,
           "engine": engine_v2.engine_versions(), "fits": fits}
    if data.get("return_resume_text"):
        # The exact text the rules assessed (profile_text of the JSON). A caller
        # that later asks for a verification merge sends this same text back.
        out["resume_text"] = resume_text
    if data.get("return_evidence_index"):
        idx = engine_v2.index_for(resume_text, prefs)
        out["evidence_index"] = {k: idx[k] for k in ("version", "index_version", "items", "roles", "total_years",
                                                     "professional_years", "families", "level", "preferences")}
    return out


def verification_input(state: dict) -> dict:
    """What a verifier needs for one job, compact: the job's scorable lines (no
    company copy, benefits or boilerplate) with the preliminary status and the
    evidence ids behind it, and the possible conflicts to confirm or refute."""
    rows = [{"id": r["id"], "cat": r["category"], "text": r["text"][:240], "status": r["status"], "ev": r["evidence"][:3]}
            for r in state["rows"] if r["status"] != "excluded"]
    return {"title": state["job"]["title"], "family": state["job"]["family"], "level": state["job"]["level"],
            "requirements": rows,
            "possible_conflicts": [{"type": c["type"], "id": c.get("requirement_id"), "text": c["text"][:200]}
                                   for c in state["conflicts"] if not c["verified"]]}


# --- inline assessment for search results ---------------------------------------

def assess_top(conn: sqlite3.Connection, resume_text: str, rows, limit: int, *, cached_only: bool = False,
               preferences: dict | None = None) -> dict[int, dict]:
    """{posting_id: canonical fit} (engine v2, preliminary) for the first `limit`
    rows. The posting's own content_hash keys the cache. cached_only: return only
    pairs already assessed, computing nothing."""
    if limit <= 0 or not normalize_ws(resume_text):
        return {}
    ensure_schema(conn)
    ids = [int(r["id"]) for r in rows[:limit]]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    texts = {r["id"]: (r["title"] or "", r["description_text"] or "", r["content_hash"]) for r in conn.execute(
        f"SELECT id, title, description_text, content_hash FROM postings WHERE id IN ({marks})", ids)}
    out: dict[int, dict] = {}
    for pid in ids:
        title, text, chash = texts.get(pid, ("", "", None))
        if len(normalize_ws(text)) < 50:
            continue
        got = engine_v2.assess_cached(conn, resume_text, text, title, preferences=preferences, job_hash=chash,
                                      cached_only=cached_only)
        if got is None:
            continue
        state, rv, jh = got
        out[pid] = engine_v2.to_canonical(state, resume_version=rv, job_hash=jh, posting_id=pid)
    return out


# --- the display copy of Flockara's AI review -----------------------------------

ENRICH_STATUSES = ("pending", "completed", "failed", "ineligible", "off", "preliminary")
# A review still "pending" after this long is treated as failed (not shown, and
# offered again): Flockara fails a review whose worker died, but that sweep does
# not report back, so without this the page would say "Checking" forever.
# Offering again is bounded on Flockara's side (FIT_ENRICH_MAX_ATTEMPTS).
STALE_PENDING_MINUTES = 30


def store_enrichment(conn: sqlite3.Connection, user_slug: str, posting_id: int, resume_ver: str, job_hash: str,
                     status: str, *, reason: str | None = None, payload: dict | None = None) -> bool:
    if status not in ENRICH_STATUSES or not user_slug or not resume_ver or not job_hash:
        return False
    ensure_schema(conn)
    conn.execute(
        "INSERT INTO fit_ai_enrichment (user_slug, posting_id, resume_version, job_hash, status, reason, payload_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_slug, posting_id, resume_version, job_hash) DO UPDATE SET "
        # A finished review is never replaced by a later pending/ineligible
        # notice for the same inputs (a repeat search must not hide it).
        "status = CASE WHEN fit_ai_enrichment.status = 'completed' AND excluded.status != 'completed' "
        "         THEN fit_ai_enrichment.status ELSE excluded.status END, "
        "reason = CASE WHEN fit_ai_enrichment.status = 'completed' AND excluded.status != 'completed' "
        "         THEN fit_ai_enrichment.reason ELSE excluded.reason END, "
        "payload_json = COALESCE(excluded.payload_json, fit_ai_enrichment.payload_json), "
        "updated_at = excluded.updated_at",
        (user_slug, int(posting_id), resume_ver, job_hash, status, (reason or "")[:200] or None,
         json.dumps(payload, ensure_ascii=False) if payload is not None else None, utcnow()),
    )
    conn.commit()
    return True


def enrichment_for(conn: sqlite3.Connection, user_slug: str, resume_ver: str,
                   keys: dict[int, str]) -> dict[int, dict]:
    """{posting_id: {status, reason, payload}} for the given {posting_id: job_hash}.
    A row for an older resume text or an older posting version is not
    returned: that is the invalidation, by key."""
    if not keys or not user_slug or not resume_ver:
        return {}
    ensure_schema(conn)
    ids = list(keys)[:500]
    marks = ",".join("?" * len(ids))
    out = {}
    from datetime import datetime, timedelta, timezone
    stale_before = (datetime.now(timezone.utc) - timedelta(minutes=STALE_PENDING_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in conn.execute(
            f"SELECT posting_id, job_hash, status, reason, payload_json, updated_at FROM fit_ai_enrichment "
            f"WHERE user_slug = ? AND resume_version = ? AND posting_id IN ({marks})", [user_slug, resume_ver, *ids]):
        if keys.get(r["posting_id"]) != r["job_hash"]:
            continue
        status = r["status"]
        if status == "pending" and (r["updated_at"] or "") < stale_before:
            status = "failed"
        payload = json.loads(r["payload_json"]) if r["payload_json"] else None
        if status == "completed" and isinstance(payload, dict) and payload.get("engine") \
                and payload["engine"] != engine_v2.engine_versions():
            continue                       # verified by an older engine: ask again rather than show it
        out[r["posting_id"]] = {"status": status, "reason": r["reason"], "payload": payload}
    return out


# --- the person's verification state, as Flockara last reported it ------------

ACCOUNT_STATES = ("ready", "key_locked", "daily_cap_reached", "globally_capped", "provider_unavailable", "disabled",
                  "degraded", "not_linked")


def set_account_state(conn: sqlite3.Connection, user_slug: str, state: str) -> None:
    if state not in ACCOUNT_STATES or not user_slug:
        return
    ensure_schema(conn)
    conn.execute("INSERT INTO fit_account_state (user_slug, state, updated_at) VALUES (?, ?, ?) "
                 "ON CONFLICT(user_slug) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
                 (user_slug, state, utcnow()))
    conn.commit()


def account_state(conn: sqlite3.Connection, user_slug: str) -> str | None:
    ensure_schema(conn)
    r = conn.execute("SELECT state FROM fit_account_state WHERE user_slug = ?", (user_slug,)).fetchone()
    return r["state"] if r else None
