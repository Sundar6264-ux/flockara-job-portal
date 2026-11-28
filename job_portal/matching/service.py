"""The seam the web routes call. Everything above this (retrieval, assessment,
policy, persistence, worker) stays UI-agnostic; everything here is about
turning a signed-in request into a durable operation and reading one back for
a template.

No assessment ever runs in this module or on the request thread - a route
starts or resumes an operation and polls it. The worker does the work.
"""

from __future__ import annotations

import json
import sqlite3

from . import evidence, engine_v2, persistence, retrieval, worker
from .schemas import POLICY_VERSION, RULE_ASSESSOR_VERSION, SCHEMA_VERSION
from .textutil import MIN_RESUME_CHARS, normalize_ws, resume_version

_CLARIFY_HEADER = "[Candidate clarifications]"


def ensure_ready(db_path) -> None:
    """Idempotent: guarantees the worker thread (and, on first run, the index)
    exist. Cheap to call at the top of every route."""
    worker.ensure_started(db_path)


# --- retrieval ---------------------------------------------------------

def search_candidates(conn: sqlite3.Connection, resume_text: str, *, keywords: str = "",
                      limit: int = 20) -> dict:
    status = persistence.index_status(conn)
    if not status["count"]:
        return {"index_ready": False, "candidates": [], "index_status": status,
                "note": "The fit index is still building. This is a one-time step; try again shortly."}
    if not normalize_ws(resume_text):
        return {"index_ready": True, "candidates": [], "index_status": status,
                "note": "Add your resume above to find roles to check."}
    try:
        rows = retrieval.retrieve(conn, resume_text, keywords=keywords, limit=limit)
    except ValueError as exc:
        return {"index_ready": True, "candidates": [], "index_status": status, "note": str(exc)}
    return {"index_ready": True, "candidates": rows, "index_status": status, "note": ""}


# --- operations ------------------------------------------------------

def current_resume_version(resume_text: str) -> str:
    return resume_version(resume_text, "")


def start_assessment(conn: sqlite3.Connection, *, owner_slug: str, resume_text: str,
                     posting_id: int, base_resume_text: str | None = None,
                     addendum: str = "", parent_id: int | None = None) -> tuple[int, bool]:
    """Returns (operation_id, created_now). Reuses an existing queued/assessing/
    completed operation for the same (owner, resume version, posting) so a
    refresh or a double-click never pays twice."""
    base = normalize_or_raise(base_resume_text if base_resume_text is not None else resume_text)
    version = resume_version(base, addendum)

    existing = persistence.find_active_operation(conn, owner_slug, version, posting_id)
    if existing is not None:
        return int(existing["id"]), False

    snap = persistence.snapshot_get(conn, posting_id)
    title = snap["title"] if snap else f"Posting {posting_id}"
    company = snap["company_name"] if snap else None
    posting_hash = snap["content_hash"] if snap else ""

    op_id = persistence.enqueue_operation(
        conn,
        owner_slug=owner_slug,
        resume_version=version,
        resume_text=base,
        resume_addendum=addendum,
        posting_id=posting_id,
        posting_content_hash=posting_hash,
        posting_title=title,
        posting_company=company,
        assessor="engine_v2",
        policy_version=engine_v2.ENGINE_VERSION,
        schema_version=engine_v2.CANONICAL_SCHEMA_VERSION,
        rule_version=evidence.EVIDENCE_INDEX_VERSION,
        parent_id=parent_id,
    )
    return op_id, True


def submit_clarification(conn: sqlite3.Connection, *, owner_slug: str, op_id: int,
                         answers: list[tuple[str, str]]) -> tuple[int, bool]:
    """Fold the candidate's answers into a fresh operation without ever
    mutating the stored resume. Answers are also kept verbatim, timestamped."""
    op = persistence.get_operation(conn, op_id)
    if op is None or op["owner_slug"] != owner_slug:
        raise LookupError("operation not found")
    real = [(q.strip(), a.strip()) for q, a in answers if a.strip()]
    if not real:
        raise ValueError("No answers were provided.")
    persistence.add_answers(conn, owner_slug, op_id, real)

    prior = op["resume_addendum"] or ""
    lines = [prior.strip()] if prior.strip() else []
    for q, a in real:
        lines.append(f"Q: {q}\nA: {a}")
    combined_addendum = (_CLARIFY_HEADER + "\n" + "\n\n".join(lines)).strip()

    return start_assessment(
        conn,
        owner_slug=owner_slug,
        resume_text=op["resume_text"],
        base_resume_text=op["resume_text"],
        addendum=combined_addendum,
        posting_id=op["posting_id"],
        parent_id=op_id,
    )


# --- reads for templates -------------------------------------------

def operation_view(conn: sqlite3.Connection, row: sqlite3.Row, current_version: str) -> dict:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    v2 = bool(result and result.get("final"))
    matrix = (_matrix_v2(result) if v2 else _matrix(result)) if result else []
    # Render-time staleness only for a base-resume-only operation whose resume
    # version no longer matches the loaded one. A clarified operation carries
    # its own status and is not "stale" just because the base changed shape.
    render_stale = (
        not row["resume_addendum"]
        and row["status"] == "completed"
        and current_version
        and row["resume_version"] != current_version
    )
    effective_status = "stale" if (row["status"] == "stale" or render_stale) else row["status"]
    return {
        "id": row["id"],
        "posting_id": row["posting_id"],
        "posting_title": row["posting_title"],
        "posting_company": row["posting_company"],
        "status": effective_status,
        "raw_status": row["status"],
        "verdict": row["verdict"],
        "rationale": row["rationale"] or (result or {}).get("rationale", ""),
        "error": row["error"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "assessor": row["assessor"],
        "has_addendum": bool(row["resume_addendum"]),
        "addendum": row["resume_addendum"],
        "parent_id": row["parent_id"],
        "matrix": matrix,
        "clarification_questions": (result or {}).get("clarification_questions", []),
        "apply_url": (result or {}).get("apply_url"),
        "is_terminal": effective_status in ("completed", "failed", "stale"),
        # v2 only: the verdict block the Jobs page chips and the drawer show, so
        # the same assessment reads the same way everywhere.
        "engine": "v2" if v2 else "v1",
        "final": (result or {}).get("final") if v2 else None,
        "counts": (result or {}).get("counts") if v2 else None,
        "index_version": (result or {}).get("index_version", "") if v2 else "",
        # set by the router when it knows the session (matching/web._apply_verification)
        "verified": False, "can_verify": False, "verify_pending": False,
        "job_hash": (result or {}).get("posting_content_hash", ""),
        "preferred_gaps": (result or {}).get("preferred_gaps", []) if v2 else [],
    }


def get_operation_view(conn: sqlite3.Connection, owner_slug: str, op_id: int,
                       current_version: str) -> dict | None:
    row = persistence.get_operation(conn, op_id)
    if row is None or row["owner_slug"] != owner_slug:
        return None
    return operation_view(conn, row, current_version)


def list_history(conn: sqlite3.Connection, owner_slug: str, current_version: str,
                 limit: int = 30) -> list[dict]:
    return [operation_view(conn, r, current_version)
            for r in persistence.list_operations(conn, owner_slug, limit)]


def worker_status(conn: sqlite3.Connection) -> dict:
    w = worker.current()
    if w is None:
        return {"index_count": 0, "queue_depth": 0, "worker_alive": False, "index_last_build": None}
    return w.status(conn)


# --- helpers ------------------------------------------------------

def normalize_or_raise(text: str) -> str:
    cleaned = (text or "").strip()
    if len(normalize_ws(cleaned)) < MIN_RESUME_CHARS:
        raise ValueError("That resume is too short to assess. Paste the full text.")
    return cleaned


_V2_TAGS = {"supported": "supported", "listed": "listed only", "partial": "partly shown", "weak": "weak match",
            "not_shown": "not shown", "uncertain": "unclear", "conflict": "conflict"}


def _matrix_v2(result: dict) -> list[dict]:
    """One row per scorable requirement of a canonical v2 fit. Excluded lines
    (company copy, benefits, boilerplate) never reach the table."""
    rows = []
    for r in result.get("requirements", []):
        if r.get("status") == "excluded":
            continue
        c = r.get("constraints") or {}
        tags = []
        if r.get("years"):
            tags.append(f"{r['years']}+ yrs")
        if c.get("degree"):
            tags.append("degree" + (" or equiv." if c.get("degree_or_equivalent") else ""))
        if c.get("credential"):
            tags.append(str(c["credential"]))
        if c.get("location"):
            tags.append(str(c["location"]))
        if not r.get("blocking"):
            tags.append("not blocking")
        rows.append({
            "id": r["id"],
            "text": r["text"],
            "category": r.get("category", "unknown"),
            "importance": r.get("importance", "unclear"),
            "alternatives": r.get("alternatives", []) or [],
            "constraint_tags": tags,
            "status": r.get("status", "uncertain"),
            "status_label": _V2_TAGS.get(r.get("status"), r.get("status", "")),
            "resume_evidence": r.get("evidence", []) or [],
            "explanation": r.get("basis", ""),
            "clarification_question": r.get("clarification_question"),
            "relation": "",
            "verified": r.get("source") == "verification",
        })
    return rows


def _matrix(result: dict) -> list[dict]:
    by_id = {a["requirement_id"]: a for a in result.get("assessments", [])}
    rows = []
    for req in result.get("requirements", []):
        a = by_id.get(req["id"], {})
        constraints = req.get("constraints", {}) or {}
        tags = []
        if constraints.get("years"):
            tags.append(f"{constraints['years']}+ yrs")
        if constraints.get("degree"):
            tags.append("degree" + (" or equiv." if constraints.get("degree_or_equivalent") else ""))
        if constraints.get("credential"):
            tags.append(str(constraints["credential"]))
        if constraints.get("location"):
            tags.append(str(constraints["location"]))
        rows.append({
            "id": req["id"],
            "text": req["text"],
            "importance": req.get("importance", "unclear"),
            "alternatives": req.get("alternatives", []) or [],
            "constraint_tags": tags,
            "status": a.get("status", "unclear"),
            "resume_evidence": a.get("resume_evidence", []),
            "explanation": a.get("explanation", ""),
            "clarification_question": a.get("clarification_question"),
            "relation": a.get("relation", ""),
        })
    return rows
