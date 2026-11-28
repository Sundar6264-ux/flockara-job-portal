"""Everything a raw assessment payload must satisfy before a verdict is
computed or anything is shown. A structurally valid payload is not a correct
one - a real quote can still fail to back the claim - but an invalid payload
must never reach the policy or the screen.

`validate_payload` returns a list of human-readable problems; empty means it
passed. The worker turns any non-empty list into a *failed* operation with the
problems attached, never a fit verdict (reference design: "If the extracted
requirements or evidence fail validation, publish no fit verdict").
"""

from __future__ import annotations

from .schemas import IMPORTANCE, REQ_STATUS
from .textutil import normalize_ws


def validate_payload(payload: dict, resume_text: str, job_text: str) -> list[str]:
    problems: list[str] = []

    requirements = payload.get("requirements")
    assessments = payload.get("assessments")
    if not isinstance(requirements, list) or not requirements:
        return ["payload has no requirements list"]
    if not isinstance(assessments, list) or not assessments:
        return ["payload has no assessments list"]

    # ids must be exactly "1".."N", in order, no gaps, no dupes
    expected_ids = [str(i) for i in range(1, len(requirements) + 1)]
    got_ids = [str(r.get("id")) for r in requirements]
    if got_ids != expected_ids:
        problems.append(f"requirement ids are {got_ids}, expected {expected_ids}")

    for r in requirements:
        if r.get("importance") not in IMPORTANCE:
            problems.append(f"requirement {r.get('id')} has importance {r.get('importance')!r}")
        if not normalize_ws(r.get("text", "")):
            problems.append(f"requirement {r.get('id')} has no text")

    # exactly one assessment per requirement id, and no extras
    req_id_set = set(got_ids)
    seen: set[str] = set()
    for a in assessments:
        rid = str(a.get("requirement_id"))
        if rid not in req_id_set:
            problems.append(f"assessment references unknown requirement {rid!r}")
            continue
        if rid in seen:
            problems.append(f"requirement {rid} assessed more than once")
        seen.add(rid)
        if a.get("status") not in REQ_STATUS:
            problems.append(f"requirement {rid} has status {a.get('status')!r}")
    missing = req_id_set - seen
    if missing:
        problems.append(f"requirements never assessed: {sorted(missing)}")

    # every cited resume span must actually be in the assessed resume text;
    # a favourable/contradicting status with no citation is not allowed
    resume_norm = normalize_ws(resume_text)
    job_norm = normalize_ws(job_text)
    for a in assessments:
        rid = a.get("requirement_id")
        status = a.get("status")
        evidence = a.get("resume_evidence") or []
        if not isinstance(evidence, list):
            problems.append(f"requirement {rid}: resume_evidence is not a list")
            continue
        for span in evidence:
            if normalize_ws(span) and normalize_ws(span) not in resume_norm:
                problems.append(f"requirement {rid}: cited resume span not found in the assessed resume: {span[:80]!r}")
        if status in ("supported", "transferable", "contradicted") and not any(normalize_ws(s) for s in evidence):
            problems.append(f"requirement {rid}: status {status!r} with no resume evidence cited")
        for span in a.get("job_evidence", []) or []:
            if normalize_ws(span) and normalize_ws(span) not in job_norm:
                problems.append(f"requirement {rid}: cited job span not found in the posting version: {span[:80]!r}")

    return problems
