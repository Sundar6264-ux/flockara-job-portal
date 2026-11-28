"""The contracts every other module in this package shares: the vocabularies
for requirement importance, per-requirement status, operation state and final
verdict, the dataclasses that carry them, and the version strings that key the
assessment cache.

These names are the reference design's contracts copied into Job Portal, not
its file paths. Bump a `*_VERSION` whenever the thing it names changes shape or
behaviour: every cached assessment and every stored operation records the
versions it was produced under, so a bump makes stale results recomputable
rather than silently mixed with new ones.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# --- versions that key the cache -------------------------------------------

SCHEMA_VERSION = "1"        # shape of the requirement/assessment payload
RULE_ASSESSOR_VERSION = "3"  # behaviour of assessment.rule_assess (2: extractor stops emitting pay lines, headings, boilerplate; 3: question/all caps/bare cue headings, degree levels and fields)
POLICY_VERSION = "1"        # behaviour of policy.decide

# --- vocabularies ---------------------------------------------------------

# How load-bearing a job requirement is. `explicit_required` and
# `core_responsibility` are the two that can block a verdict; `preferred` and
# `unclear` never do (a missing nice-to-have does not stop `good_fit`).
IMPORTANCE = ("explicit_required", "core_responsibility", "preferred", "unclear")
BLOCKING_IMPORTANCE = ("explicit_required", "core_responsibility")

# The evidence relationship between one requirement and the resume.
#   supported        - resume evidence meets the requirement at its own wording
#   transferable     - related/equivalent evidence, exact experience not shown
#   not_demonstrated - nothing found. NOT proof the candidate lacks it
#   contradicted     - an explicit candidate fact conflicts with the requirement
#   unclear          - wording or document quality prevents any assessment
REQ_STATUS = ("supported", "transferable", "not_demonstrated", "contradicted", "unclear")

# The four things the system can tell a candidate about a posting.
VERDICTS = ("good_fit", "stretch", "not_fit", "needs_clarification")

# Processing states of one background assessment operation. These are NOT
# verdicts: a failed operation is a technical error, never "not_fit".
OP_STATES = ("queued", "assessing", "completed", "failed", "stale")
TERMINAL_OP_STATES = ("completed", "failed", "stale")

# The only assessor. Fully local and deterministic; there is no hosted-model
# path by design.
ASSESSORS = ("rule",)


# --- dataclasses -------------------------------------------------------------

@dataclass
class Requirement:
    """One individually assessable statement lifted from a job description,
    with its original wording preserved.

    `alternatives` holds an OR-group when the text offers a choice ("Python or
    Java", "degree or equivalent experience"): satisfying ANY alternative
    satisfies the requirement. `constraints` records deterministically-parsed
    facts the text states - `years` (int), `credential` (str), `location` (str),
    `degree` (bool) - so the assessor can ask the right question when the
    resume does not settle them."""
    id: str                       # "1", "2", ... contiguous, 1-based
    text: str
    importance: str               # one of IMPORTANCE
    source_hint: str = ""         # the section marker it was found under, if any
    alternatives: list[str] = field(default_factory=list)
    constraints: dict = field(default_factory=dict)


@dataclass
class RequirementAssessment:
    """The evidence verdict for exactly one Requirement, by id."""
    requirement_id: str
    status: str                   # one of REQ_STATUS
    resume_evidence: list[str] = field(default_factory=list)  # verbatim resume spans
    explanation: str = ""
    clarification_question: str | None = None
    relation: str = ""            # free text: "direct term match", "alias: postgres/postgresql", ...


@dataclass
class FitResult:
    """The whole assessment of one resume-version / posting-version pair: the
    requirement list, the per-requirement matrix, and the policy's verdict."""
    assessor: str
    schema_version: str
    verdict: str                  # one of VERDICTS
    rationale: str
    requirements: list[dict]      # asdict(Requirement)
    assessments: list[dict]       # asdict(RequirementAssessment)
    clarification_questions: list[str] = field(default_factory=list)
    policy_version: str = POLICY_VERSION

    def to_payload(self) -> dict:
        from dataclasses import asdict
        return asdict(self)
