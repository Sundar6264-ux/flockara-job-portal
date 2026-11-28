"""The canonical fit result: the one stable, versioned shape every consumer
(Job Portal's own pages, Tailorbird, the Workspace) reads a job fit through.

Nothing here decides fit on its own. The requirement matrix comes from
`assessment.rule_assess`, is checked by `validation.validate_payload`, and the
verdict comes from `policy.decide`, exactly as the /fit worker does. This module
only (1) runs that pipeline synchronously for callers that need an answer now,
with the existing `fit_assessment_cache`, (2) serializes the result into the
canonical shape, and (3) merges an optional AI review into the matrix under
strict rules and re-runs the same validation and policy on the merged matrix.

AI review rules (`apply_ai_overrides`), all enforced here, locally:

* only an existing requirement id can be changed;
* the AI may set `supported`, `transferable` or `not_demonstrated`, never
  `contradicted` or `unclear`: hard blockers are asserted by local rules only;
* a requirement the rules marked `contradicted` is never changed;
* raising a status (to supported/transferable) needs at least one quote that
  is really in the assessed resume text, or the change is rejected;
* the merged matrix must still pass `validation.validate_payload`, and its
  verdict is whatever `policy.decide` says, never what the model said.
"""

from __future__ import annotations

import sqlite3

from . import assessment, persistence, policy, validation
from .schemas import BLOCKING_IMPORTANCE, POLICY_VERSION, RULE_ASSESSOR_VERSION, SCHEMA_VERSION
from .textutil import normalize_ws, resume_version, sha256_text

CANONICAL_SCHEMA_VERSION = "1"

_STATUS_RANK = {"not_demonstrated": 0, "unclear": 0, "transferable": 1, "supported": 2, "contradicted": -1}
AI_ALLOWED_STATUS = ("supported", "transferable", "not_demonstrated")


class FitUnavailable(RuntimeError):
    """No verdict could be produced (empty resume, or a payload that failed
    validation). Never a fit judgement."""


def engine_versions() -> dict:
    return {"assessor": "rule", "rule_version": RULE_ASSESSOR_VERSION,
            "policy_version": POLICY_VERSION, "schema_version": SCHEMA_VERSION}


def engine_version_string() -> str:
    v = engine_versions()
    return f"rule{v['rule_version']}.policy{v['policy_version']}.schema{v['schema_version']}.canon{CANONICAL_SCHEMA_VERSION}"


def job_hash_for(job_text: str) -> str:
    return sha256_text(normalize_ws(job_text))


# --- the deterministic pipeline, synchronously ----------------------------------

def _run_rules(resume_text: str, job_text: str) -> dict:
    try:
        payload = assessment.rule_assess(resume_text, job_text)
    except assessment.AssessmentError as exc:
        raise FitUnavailable(str(exc)) from exc
    problems = validation.validate_payload(payload, resume_text, job_text)
    if problems:
        raise FitUnavailable("assessment failed validation: " + "; ".join(problems[:4]))
    verdict, rationale, questions = policy.decide(payload["requirements"], payload["assessments"])
    return {**payload, "verdict": verdict, "rationale": rationale,
            "clarification_questions": questions, "policy_version": POLICY_VERSION}


def assess(conn: sqlite3.Connection | None, resume_text: str, job_text: str, *,
           job_hash: str | None = None) -> tuple[dict, str, str]:
    """(raw_result, resume_version, job_hash). Uses and fills the same
    `fit_assessment_cache` the /fit worker uses, so a pair assessed once is
    never recomputed while neither text nor engine version changes."""
    if not normalize_ws(resume_text):
        raise FitUnavailable("Resume text is empty.")
    if not normalize_ws(job_text):
        raise FitUnavailable("Job description is empty.")
    rv = resume_version(resume_text, "")
    jh = job_hash or job_hash_for(job_text)
    key = persistence.cache_key(rv, jh, "rule", POLICY_VERSION, SCHEMA_VERSION, RULE_ASSESSOR_VERSION)
    if conn is not None:
        cached = persistence.cache_get(conn, key)
        if cached is not None:
            return cached["result"], rv, jh
    result = _run_rules(resume_text, job_text)
    if conn is not None:
        try:
            persistence.cache_put(conn, key, result["verdict"], result["rationale"], result)
        except sqlite3.Error:
            pass        # a cache write must never cost the caller its answer
    return result, rv, jh


def cached(conn: sqlite3.Connection, resume_text: str, job_text: str, job_hash: str | None) -> tuple[dict, str, str] | None:
    """The cached result for this pair, or None. Never computes: for pages that
    must not wait (search results) and show what is already known."""
    rv = resume_version(resume_text, "")
    jh = job_hash or job_hash_for(job_text)
    hit = persistence.cache_get(conn, persistence.cache_key(rv, jh, "rule", POLICY_VERSION, SCHEMA_VERSION,
                                                            RULE_ASSESSOR_VERSION))
    return (hit["result"], rv, jh) if hit else None


# --- serialization ----------------------------------------------------------

def _row(req: dict, a: dict) -> dict:
    return {
        "id": req["id"],
        "text": req.get("text", ""),
        "importance": req.get("importance", "unclear"),
        "blocking": req.get("importance") in BLOCKING_IMPORTANCE,
        "alternatives": list(req.get("alternatives") or []),
        "constraints": dict(req.get("constraints") or {}),
        "status": a.get("status", "unclear"),
        "evidence": list(a.get("resume_evidence") or []),
        "explanation": a.get("explanation", ""),
        "relation": a.get("relation", ""),
        "clarification_question": a.get("clarification_question"),
        "source": a.get("source", "rule"),
        "rule_status": a.get("rule_status", a.get("status", "unclear")),
    }


def to_canonical(result: dict, *, resume_version: str, job_hash: str, posting_id: int | None = None,
                 ai: dict | None = None) -> dict:
    """The stable shape. Lists hold compact requirement entries so a consumer
    can render any section without walking the whole matrix."""
    by_id = {a["requirement_id"]: a for a in result.get("assessments", [])}
    rows = [_row(r, by_id.get(r["id"], {})) for r in result.get("requirements", [])]

    def pick(pred):
        return [{"id": r["id"], "text": r["text"], "importance": r["importance"], "evidence": r["evidence"],
                 "source": r["source"]} for r in rows if pred(r)]

    unresolved = ("not_demonstrated", "unclear")
    return {
        "schema": "flockara.canonical_fit",
        "schema_version": CANONICAL_SCHEMA_VERSION,
        "engine": engine_versions(),
        "resume_version": resume_version,
        "job": {"content_hash": job_hash, "posting_id": posting_id},
        "verdict": result.get("verdict"),
        "rationale": result.get("rationale", ""),
        "supported": pick(lambda r: r["status"] == "supported"),
        "transferable": pick(lambda r: r["status"] == "transferable"),
        "missing": pick(lambda r: r["blocking"] and r["status"] in unresolved),
        "preferred_gaps": pick(lambda r: not r["blocking"] and r["status"] in unresolved),
        "hard_blockers": pick(lambda r: r["status"] == "contradicted"),
        "clarifications": [{"requirement_id": r["id"], "question": r["clarification_question"]}
                           for r in rows if r["clarification_question"]],
        "counts": {
            "requirements": len(rows),
            "blocking": sum(1 for r in rows if r["blocking"]),
            "supported": sum(1 for r in rows if r["status"] == "supported"),
            "transferable": sum(1 for r in rows if r["status"] == "transferable"),
            "unresolved_blocking": sum(1 for r in rows if r["blocking"] and r["status"] in unresolved),
        },
        "requirements": rows,
        "ai": ai,
    }


# --- merging an AI review ---------------------------------------------------------

# Typographic variants a model may swap when quoting. Every mapping is one
# character to one character, so an index found in the folded text is the same
# index in the resume's own text.
_FOLD = str.maketrans({"\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2018": "'", "\u2019": "'",
                       "\u201c": '"', "\u201d": '"', "\u00a0": " "})


def _locate(span: str, resume_norm: str, resume_low: str) -> str | None:
    """The span as it really appears in the resume, or None. Case, whitespace
    and dash/quote style are ignored for the search; what is returned is always
    the resume's own slice (which the validator then accepts)."""
    s = normalize_ws(span)
    if len(s) < 3:
        return None
    if s in resume_norm:
        return s
    i = resume_low.translate(_FOLD).find(s.lower().translate(_FOLD))
    return resume_norm[i:i + len(s)] if i >= 0 else None


def apply_ai_overrides(result: dict, overrides: list[dict], resume_text: str, job_text: str) -> tuple[dict, list, list]:
    """(merged_result, applied, rejected). `result` is not modified."""
    reqs = {r["id"]: r for r in result.get("requirements", [])}
    assessments = {a["requirement_id"]: dict(a) for a in result.get("assessments", [])}
    resume_norm = normalize_ws(resume_text)
    resume_low = resume_norm.lower()
    applied, rejected = [], []
    for ov in overrides or []:
        if not isinstance(ov, dict):
            continue
        rid = str(ov.get("requirement_id", ""))
        status = ov.get("status")
        reason = normalize_ws(str(ov.get("reasoning") or ""))[:600]
        base = assessments.get(rid)
        if rid not in reqs or base is None:
            rejected.append({"requirement_id": rid, "why": "unknown requirement"})
            continue
        if status not in AI_ALLOWED_STATUS:
            rejected.append({"requirement_id": rid, "why": f"status {status!r} is not one the review may set"})
            continue
        if base["status"] == "contradicted":
            rejected.append({"requirement_id": rid, "why": "a stated conflict found by the rules is never overridden"})
            continue
        if status == base["status"]:
            continue
        raising = _STATUS_RANK[status] > _STATUS_RANK.get(base["status"], 0)
        quotes, unfound = [], 0
        for q in ov.get("evidence") or []:
            if isinstance(q, str) and normalize_ws(q):
                found = _locate(q, resume_norm, resume_low)
                if found is None:
                    unfound += 1
                elif found not in quotes:
                    quotes.append(found)
        if raising and not quotes:
            rejected.append({"requirement_id": rid, "why": "no quote from the resume backs this"})
            continue
        if raising and unfound:
            # Seen on the first real run: a raise backed by one real line plus
            # lines copied from the job description. A review that quotes the
            # job as if it were the resume is not trusted for that requirement.
            rejected.append({"requirement_id": rid, "why": "a quoted line is not in the resume"})
            continue
        years = (reqs[rid].get("constraints") or {}).get("years")
        if status == "supported" and years:
            shown = [int(m.group(1)) for q in quotes for m in assessment._YEARS_NEAR_RE.finditer(q)]
            if not shown or max(shown) < int(years):
                # Same rule the assessor holds itself to: a stated N+ years is
                # met only when the duration is shown. Without it, related
                # evidence at most.
                status = "transferable"
                if status == base["status"]:
                    continue
        if status == "not_demonstrated":
            evidence = []
        elif quotes:
            evidence = quotes[:3]
        else:
            evidence = list(base.get("resume_evidence") or [])
        question = ov.get("clarification_question") if isinstance(ov.get("clarification_question"), str) else None
        if status == "not_demonstrated" and not question:
            question = base.get("clarification_question")
        if status == "supported":
            question = None
        if question and reqs[rid].get("importance") not in BLOCKING_IMPORTANCE:
            question = None                 # same rule as the assessor: a nice-to-have asks nothing
        assessments[rid] = {
            "requirement_id": rid,
            "status": status,
            "resume_evidence": evidence,
            "explanation": ("Reviewed semantically: " + reason) if reason else "Reviewed semantically.",
            "clarification_question": normalize_ws(question)[:300] if question else None,
            "relation": "semantic review",
            "source": "ai",
            "rule_status": base["status"],
        }
        applied.append({"requirement_id": rid, "from": base["status"], "to": status})

    merged_assessments = [assessments[r["id"]] for r in result.get("requirements", []) if r["id"] in assessments]
    merged = {**result, "assessments": merged_assessments}
    problems = validation.validate_payload(merged, resume_text, job_text)
    if problems:
        # Should not happen given the checks above; if it does, the review is
        # dropped whole rather than half applied.
        return result, [], rejected + [{"requirement_id": "*", "why": "merged review failed validation"}]
    verdict, rationale, questions = policy.decide(merged["requirements"], merged["assessments"])
    merged.update({"verdict": verdict, "rationale": rationale, "clarification_questions": questions})
    return merged, applied, rejected
