"""The deterministic verdict function. A model never decides fit here: it
produces the per-requirement evidence matrix, this function - and only this
function - turns a *validated* matrix into one of the four verdicts.

Rules, applied strictly in order (reference design, section 3):

1. A verified hard blocker wins even with unrelated facts unknown: any blocking
   requirement marked `contradicted` -> `not_fit`.
2. Otherwise material uncertainty wins: any blocking requirement marked
   `not_demonstrated` or `unclear` -> `needs_clarification`, carrying the
   targeted questions.
3. Otherwise, if there is at least one blocking requirement and all blocking
   requirements are `supported` or `transferable`:
      all `supported`            -> `good_fit`
      at least one `transferable` -> `stretch`
4. Otherwise (no blocking requirement could be read) -> `needs_clarification`.

Non-blocking requirements (`preferred`, `unclear` importance) never move the
verdict down: a missing nice-to-have is listed, not counted against fit. No
arbitrary weights: many optional matches cannot outvote one mandatory gap.
"""

from __future__ import annotations

from .schemas import BLOCKING_IMPORTANCE, POLICY_VERSION

_ = POLICY_VERSION  # re-exported for callers that record it


def decide(requirements: list[dict], assessments: list[dict]) -> tuple[str, str, list[str]]:
    """Return (verdict, rationale, clarification_questions).

    Assumes the payload already passed `validation.validate_payload`: one
    assessment per requirement, ids aligned, statuses in vocabulary.
    """
    importance_by_id = {r["id"]: r.get("importance", "unclear") for r in requirements}
    blocking = [
        a for a in assessments
        if importance_by_id.get(a["requirement_id"], "unclear") in BLOCKING_IMPORTANCE
    ]

    questions = [
        a["clarification_question"]
        for a in assessments
        if a.get("clarification_question")
    ]

    contradicted = [a for a in blocking if a["status"] == "contradicted"]
    if contradicted:
        ids = ", ".join(a["requirement_id"] for a in contradicted)
        return (
            "not_fit",
            f"Requirement {ids} is a stated non-negotiable that an explicit candidate "
            f"fact conflicts with. The full matrix is kept for manual review.",
            questions,
        )

    # Unresolved = not established, OR only transferable evidence WITH an open
    # question whose answer could still move the verdict (e.g. degree-or-
    # equivalent relying on unverified experience). "Preserve needs_clarification
    # when an answer could change the outcome."
    unresolved = [
        a for a in blocking
        if a["status"] in ("not_demonstrated", "unclear")
        or (a["status"] == "transferable" and a.get("clarification_question"))
    ]
    if unresolved:
        ids = ", ".join(a["requirement_id"] for a in unresolved)
        return (
            "needs_clarification",
            f"Requirement {ids} is stated as required but not established by the resume. "
            f"An answer to the listed question(s) could change the verdict; nothing is "
            f"assumed in the meantime.",
            questions,
        )

    if blocking:
        transferable = [a for a in blocking if a["status"] == "transferable"]
        if transferable:
            ids = ", ".join(a["requirement_id"] for a in transferable)
            return (
                "stretch",
                f"Every stated requirement has supporting or closely related evidence, but "
                f"requirement {ids} rests on transferable evidence rather than the exact "
                f"experience asked for. Not a claim of full qualification.",
                questions,
            )
        return (
            "good_fit",
            "Every explicitly stated requirement has direct supporting evidence in the "
            "resume. Scope, seniority and recency still warrant a read of the matrix "
            "below; optional gaps, if any, are listed and do not block this verdict.",
            questions,
        )

    return (
        "needs_clarification",
        "The posting did not expose enough clearly structured requirements for a reliable "
        "decision. The description should be reviewed directly.",
        questions,
    )
