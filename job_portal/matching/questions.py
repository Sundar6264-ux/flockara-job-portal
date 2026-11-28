"""Clarification questions for a v2 fit, written locally from the gaps.

The Fit check tab asks rather than guesses: a requirement the resume does not
show is never counted as proof the person lacks it, it becomes a question whose
answer is folded into a fresh assessment (service.submit_clarification). Engine
v1 produced these in policy.decide; v2 keeps the verdict rules free of wording,
so they are written here from the canonical fit, with no model and no cost.

One question per unsettled blocking requirement, most important first, capped:
a page of twenty questions is not a question, it is a form nobody fills in.
"""

from __future__ import annotations

MAX_QUESTIONS = 6
# Worth asking about, in this order. Responsibilities and preferred extras are
# never blocking, so they are never asked about.
_ORDER = ("certification_clearance", "education", "experience", "required_skill", "legal_work_auth",
          "location", "hard_eligibility")
_ASK = {"not_shown", "weak", "uncertain", "partial", "listed"}


def _one(row: dict) -> str:
    text = (row.get("text") or "").rstrip(". ")
    cat = row.get("category")
    years = row.get("years")
    if cat == "experience" and years:
        return (f'The posting asks for {years}+ years: "{text}". How many years do you have, '
                "and which role covers them?")
    if cat == "certification_clearance":
        return f'Do you hold this, and is it current: "{text}"?'
    if cat == "education":
        return f'How do you meet this, by degree or by equivalent experience: "{text}"?'
    if cat == "legal_work_auth":
        return f'What is your status for this: "{text}"?'
    if cat == "location":
        return f'Does this work for you: "{text}"?'
    if cat == "hard_eligibility":
        return f'Can you meet this: "{text}"?'
    if row.get("status") in ("listed", "partial", "weak"):
        return f'Your resume mentions this but does not show the work: "{text}". Where have you done it?'
    return f'Where have you done this: "{text}"?'


def for_fit(fit: dict, limit: int = MAX_QUESTIONS) -> list[str]:
    """Questions for the requirements this fit could not settle, best first."""
    rows = [r for r in fit.get("requirements") or []
            if r.get("blocking") and r.get("status") in _ASK and (r.get("text") or "").strip()]
    rows.sort(key=lambda r: (_ORDER.index(r["category"]) if r.get("category") in _ORDER else len(_ORDER),
                             0 if r.get("status") in ("not_shown", "uncertain") else 1))
    out, seen = [], set()
    for r in rows:
        q = _one(r)
        if q.lower() in seen:
            continue
        seen.add(q.lower())
        out.append(q)
        if len(out) >= limit:
            break
    return out


def annotate(fit: dict, limit: int = MAX_QUESTIONS) -> dict:
    """The same fit with its questions attached, on the rows and at the top."""
    questions = for_fit(fit, limit)
    asked = set(questions)
    for r in fit.get("requirements") or []:
        if r.get("blocking") and r.get("status") in _ASK:
            q = _one(r)
            r["clarification_question"] = q if q in asked else None
    fit["clarifications"] = questions
    return fit
