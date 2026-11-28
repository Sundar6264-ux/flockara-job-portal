"""Compare one resume with one job's requirements, requirement by requirement,
and return the evidence matrix. This module does NOT decide the final verdict -
that is `policy.decide`, run on the validated output of this module.

`rule_assess` is the only assessor: a fully local, deterministic, zero-cost
baseline. There is no hosted-model path - by design, Job Portal stays free and
offline. It cites only real resume sentences, marks a requirement `supported`
only when a load-bearing term appears in described work, `transferable` when
the term is only in a skills list (or bridges through a curated exact
synonym), and `not_demonstrated` otherwise. `not_demonstrated` is never "the
candidate lacks this" - it is "the resume does not show it", and every
blocking one gets a targeted question. The one contradiction it will assert is
an explicitly expired / disclaimed mandatory credential; nothing else ever
produces `contradicted`. Anything it cannot establish from local evidence
becomes `needs_clarification` downstream, never an invented fit decision.
"""

from __future__ import annotations

import re

from . import degrees
from .normalize import EXACT_TOKEN_EQUIVALENTS
from .requirements import extract_requirements
from .schemas import RULE_ASSESSOR_VERSION, SCHEMA_VERSION, RequirementAssessment
from .textutil import normalize_ws, sentences, token_set, tokens


class AssessmentError(RuntimeError):
    """The assessor could not produce a result. Surfaces to the operation as a
    technical failure, never as a fit verdict."""


# Single-token equivalences. The table lives in normalize.py so the canonical
# candidate profile and this assessor share one source; the contents are
# exactly what this module always defined here, so behaviour is unchanged.
# Growing it changes verdicts: bump schemas.RULE_ASSESSOR_VERSION if you do.
ALIASES: dict[str, set[str]] = EXACT_TOKEN_EQUIVALENTS

# Cues that, next to a named credential, mark it as no longer held. Used only
# for the one narrow contradiction rule below.
_EXPIRED_CUE = re.compile(
    r"\b(expired|lapsed|no longer (?:active|valid|current|hold)|"
    r"not (?:currently )?(?:certified|licen[sc]ed)|let (?:it|my \w+) lapse|"
    r"former(?:ly)? (?:certified|licen[sc]ed))\b",
    re.I,
)
_NONNEGOTIABLE_CUE = re.compile(
    r"\b(non-negotiable|must (?:currently )?hold|must be (?:currently )?"
    r"(?:certified|licen[sc]ed)|active .{0,20}(?:certification|licen[sc]e) "
    r"(?:is )?required|required to hold)\b",
    re.I,
)
_CREDENTIAL_HINT = re.compile(
    r"\b(certification|certificate|certified|licen[sc]e|licen[sc]ed|"
    r"pmp|cpa|cfa|rn|clearance|accreditation)\b",
    re.I,
)


def _expand(terms: set[str]) -> set[str]:
    """Add curated exact-synonym variants (postgres<->postgresql, go<->golang).
    These are naming variants of the same thing, so a match through one still
    counts as direct evidence of the other - not merely 'transferable'."""
    expanded = set(terms)
    for term in list(terms):
        expanded |= ALIASES.get(term, set())
    return expanded


_LISTING_HEAD = re.compile(
    r"^\s*(skills?|technolog(?:y|ies)|tech stack|tool(?:s|ing)|proficient|"
    r"proficiencies|competenc(?:y|ies)|expertise|stack|languages?)\b[:\-]?",
    re.I,
)


def _is_listing(sent: str) -> bool:
    """A bare skills/tools enumeration, not described work. A term found only
    here is 'listed', which the reference design says to keep distinct from
    'used in a project' or 'demonstrated in a responsibility' - so it earns
    `transferable`, not `supported`."""
    if _LISTING_HEAD.search(sent):
        return True
    commas = sent.count(",")
    words = len(sent.split())
    return commas >= 4 and words / (commas + 1) <= 4.0


# Over-generic requirement words. When these are the ONLY overlap between a
# requirement and the resume, that is not evidence of the requirement - a
# resume mentioning "production" does not thereby satisfy "production Kafka
# experience". They are stripped before the match; a requirement made only of
# these has nothing discriminating and comes back not_demonstrated.
#
# `building`/`record`/`processing`/`states`/`united` added 2026-09-11 after
# a live QA audit found each one, alone, establishing a requirement it had
# nothing to do with: "processing" and "building" are gerund/domain filler
# of exactly the kind "developing"/"engineering"/"designing" already cover
# here (a stemming gap - "process"/"processes" were already listed but not
# "processing"); "record" is filler the same way "impact"/"ownership"
# already are; "states"/"united" are real English words but, tokenized
# lowercase, they are never the actual load-bearing term of a requirement -
# a resume mentioning "United States" anywhere (an address, a past
# employer's HQ, unrelated prose) should not thereby satisfy a work-
# authorization or clearance requirement that happens to also contain the
# word "states". These are requirement-side only (removed from the
# candidate terms a requirement can be proven by); a resume sentence can
# still freely contain any of these words without penalty.
_GENERIC = frozenset("""
production pipeline pipelines system systems systemic platform platforms data
software hardware development developing engineer engineering cloud code coding
testing tested test tests design designing services service application
applications app apps tools tooling tool process processes processing environment
environments team teams business product products customer customers user users
solution solutions project projects technical technology feature features
performance quality scale scalable modern best practices stakeholders
cross-functional agile scrum collaboration communication ownership impact
building record states united
""".split())


def evidence_for(resume_text: str, requirement_text: str) -> tuple[list[str], str, str]:
    """Return (cited_resume_sentences, status, relation) where status is
    'supported', 'transferable', or '' (nothing found). Every returned string is
    a real, normalised resume sentence, so a citation check always resolves it.

    supported     - a load-bearing requirement term (or its exact synonym)
                    appears in a resume sentence that reads as described work.
    transferable  - the term appears, but only inside a bare skills list, so
                    depth of experience is not established.

    Generic filler ("production", "pipeline", ...) is removed before matching:
    only a discriminating term counts as evidence.
    """
    key_terms = token_set(requirement_text)
    discriminating = key_terms - _GENERIC
    if not discriminating:
        return [], "", ""
    match_terms = _expand(discriminating)

    prose_hits: list[str] = []
    listing_hits: list[str] = []
    hit_term = ""
    for sent in sentences(resume_text):
        overlap = token_set(sent) & match_terms
        if not overlap:
            continue
        if not hit_term:
            hit_term = sorted(overlap)[0]
        (listing_hits if _is_listing(sent) else prose_hits).append(sent)

    def _relation(kind: str) -> str:
        via = "" if hit_term in discriminating else f" (via synonym '{hit_term}')"
        return f"'{hit_term}' {kind} in the resume{via}"

    if prose_hits:
        return prose_hits[:3], "supported", _relation("appears in described work")
    if listing_hits:
        return listing_hits[:3], "transferable", _relation("appears only in a skills list")
    return [], "", ""


_STATUS_RANK = {"supported": 2, "transferable": 1, "": 0}


def _best_of_alternatives(resume_text: str, phrases: list[str]) -> tuple[list[str], str, str, str]:
    """For an OR-group ('Python or Java'): the requirement is met if ANY branch
    is. Returns the strongest branch's (cited, status, relation, phrase)."""
    best = ([], "", "", "")
    for phrase in phrases:
        cited, status, relation = evidence_for(resume_text, phrase)
        if _STATUS_RANK[status] > _STATUS_RANK[best[1]]:
            best = (cited, status, f"alternative '{phrase}': {relation}", phrase)
    return best


_YEARS_NEAR_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I)


def _years_in_resume(resume_text: str, terms: set[str]) -> int | None:
    """The largest year count stated in a resume sentence that also mentions one
    of `terms`, or in an explicit 'N years of <term>' / '<term> (N years)'
    phrasing. Conservative: no sentence tie => None (ask, do not assume)."""
    if not terms:
        return None
    match_terms = _expand(terms)
    best: int | None = None
    for sent in sentences(resume_text):
        if not (token_set(sent) & match_terms):
            continue
        for m in _YEARS_NEAR_RE.finditer(sent):
            n = int(m.group(1))
            if best is None or n > best:
                best = n
    return best


_LOC_CONFLICT_RE = re.compile(
    r"\b(remote[- ]only|fully remote|only (?:open to|considering) remote|"
    r"will not relocate|cannot relocate|not (?:able|willing|open) to relocat\w*|"
    r"no relocation|not open to on-?site|remote positions only)\b",
    re.I,
)


def _resume_location_conflict(resume_text: str) -> str | None:
    for sent in sentences(resume_text):
        if _LOC_CONFLICT_RE.search(sent):
            return sent
    return None


def _credential_in_resume(resume_text: str, credential: str) -> str | None:
    cred_terms = token_set(credential)
    if not cred_terms:
        return None
    for sent in sentences(resume_text):
        st = token_set(sent)
        if (st & cred_terms) and _CREDENTIAL_HINT.search(sent) and not _EXPIRED_CUE.search(sent):
            return sent
    return None


def _contradiction(resume_text: str, requirement_text: str) -> str | None:
    """The one narrow contradiction the baseline is willing to assert: the
    requirement names a mandatory, currently-active credential, and a resume
    sentence names that same credential together with an expiry/disclaimer cue.
    Returns the citing resume sentence, or None. Everything else that might be a
    conflict is left to a question."""
    if not (_NONNEGOTIABLE_CUE.search(requirement_text) and _CREDENTIAL_HINT.search(requirement_text)):
        return None
    req_terms = token_set(requirement_text)
    for sent in sentences(resume_text):
        if not _EXPIRED_CUE.search(sent):
            continue
        sent_terms = token_set(sent)
        # the resume line must be about the same credential, not just any expiry
        if sent_terms & req_terms and _CREDENTIAL_HINT.search(sent):
            return sent
    return None


_BLOCKING = ("explicit_required", "core_responsibility")


def _q(req, text: str) -> str | None:
    """A clarification question only for a blocking requirement - a missing
    nice-to-have does not need one."""
    return text if req.importance in _BLOCKING else None


def _not_demonstrated(req, why: str, question: str, *, note: str = "") -> RequirementAssessment:
    return RequirementAssessment(
        requirement_id=req.id,
        status="not_demonstrated",
        resume_evidence=[],
        explanation=(why + " This is not evidence the candidate lacks it, only that "
                     "the resume does not establish it." + (f" {note}" if note else "")),
        clarification_question=_q(req, question),
        relation="",
    )


def _assess_one(resume_text: str, req) -> RequirementAssessment:
    c = req.constraints or {}

    if req.importance == "unclear":
        return RequirementAssessment(
            requirement_id=req.id, status="unclear",
            explanation=("The posting's requirements are not in a form this local parser can "
                         "read line by line, so it cannot assess them here."),
            clarification_question="Paste this posting's key requirements so they can be checked one by one.",
        )

    # 1. Hard blocker: an explicitly expired / disclaimed mandatory credential.
    conflict = _contradiction(resume_text, req.text)
    if conflict:
        return RequirementAssessment(
            requirement_id=req.id, status="contradicted", resume_evidence=[conflict],
            explanation=("The resume states this mandatory credential is no longer active. If the "
                         "posting truly makes it non-negotiable this is a hard blocker; if it has "
                         "since been renewed, that changes the answer."),
            relation="explicit expiry/disclaimer of a named mandatory credential",
        )

    # 2. Location / onsite constraint - practical compatibility, not qualification.
    if c.get("location"):
        loc_conflict = _resume_location_conflict(resume_text)
        if loc_conflict:
            return RequirementAssessment(
                requirement_id=req.id, status="contradicted", resume_evidence=[loc_conflict],
                explanation=(f"The posting states a location/onsite constraint ({c['location']!r}) and "
                             "the resume explicitly rules that out."),
                relation="explicit location/relocation refusal vs a stated onsite requirement",
            )
        return _not_demonstrated(
            req, f"The posting states a location/onsite constraint ({c['location']!r}); the resume does not address it.",
            f"This role is {c['location']!r}. Does that work for you?",
        )

    # 3. Degree ask.
    if c.get("degree"):
        return _assess_degree(resume_text, req, c)

    # 4. Named credential ask.
    if c.get("credential"):
        got = _credential_in_resume(resume_text, c["credential"])
        if got:
            return RequirementAssessment(
                requirement_id=req.id, status="supported", resume_evidence=[got],
                explanation=f"The resume names {c['credential']!r}. Current/active status still warrants a check.",
                relation="credential named on the resume",
            )
        return _not_demonstrated(
            req, f"The posting requires {c['credential']!r} and the resume does not name it.",
            f"Do you currently hold {c['credential']!r}?",
        )

    # 5. Skill / experience term(s), with OR-alternatives if present.
    if req.alternatives:
        cited, status, relation, _phrase = _best_of_alternatives(resume_text, req.alternatives)
        alt_note = "Any one of: " + " / ".join(req.alternatives) + "."
    else:
        cited, status, relation = evidence_for(resume_text, req.text)
        alt_note = ""

    if status in ("supported", "transferable"):
        # 6. Years minimum, if stated - the requirement as worded ("N years of X")
        #    is only met when both the skill AND the duration are shown.
        years = c.get("years")
        if years:
            terms = token_set(" ".join(req.alternatives) if req.alternatives else req.text) - _GENERIC
            shown = _years_in_resume(resume_text, terms)
            if shown is None or shown < years:
                return RequirementAssessment(
                    requirement_id=req.id, status="not_demonstrated", resume_evidence=cited,
                    explanation=(f"The skill is present in the resume ({relation}), but the {years}+ year "
                                 "minimum this requirement states is not established by the text."
                                 + (f" {alt_note}" if alt_note else "")),
                    clarification_question=_q(req, f"The posting asks for {years}+ years here. How many years do you have?"),
                    relation=relation,
                )
            relation = f"{relation}; {shown}+ years shown"
        return RequirementAssessment(
            requirement_id=req.id, status=status, resume_evidence=cited,
            explanation=(("A load-bearing term appears in described work on the resume."
                          if status == "supported" else
                          "The term is present but only in a skills list, so the depth this requirement "
                          "asks for is not established.") + (f" {alt_note}" if alt_note else "")),
            relation=relation,
        )

    return _not_demonstrated(
        req, "The resume does not contain text establishing this requirement.",
        f"Do you have direct experience with: {req.text}", note=alt_note,
    )


def _assess_degree(resume_text: str, req, c: dict) -> RequirementAssessment:
    """Degree asks, by level and field (degrees.py). A held degree meets the
    ask only at or above the lowest level the ask accepts; a lower one never
    does. A named field must be named on the resume's degree too: "or a
    related field" turns a mismatch into a question, a strict field makes it
    not demonstrated. Nothing here ever asserts `contradicted`."""
    need = degrees.required_level(req.text)
    ask = degrees.required_fields(req.text)
    need_name = degrees.NAMES.get(need, "") if need else ""
    field_label = " / ".join(ask.labels[:3])
    held = degrees.resume_degrees(resume_text)
    equivalent_ok = c.get("degree_or_equivalent") and _has_any_experience(resume_text)

    def by_experience(why: str) -> RequirementAssessment:
        return RequirementAssessment(
            requirement_id=req.id, status="transferable", resume_evidence=_experience_lines(resume_text),
            explanation=why + " The posting allows equivalent experience and the resume shows work history. "
                              "Whether it counts as equivalent needs review.",
            relation="degree-or-equivalent: relying on experience",
            clarification_question=_q(req, "The posting accepts a degree OR equivalent experience. "
                                           "Roughly how many years of relevant experience do you have?"),
        )

    if not held:
        if equivalent_ok:
            return by_experience("No degree is stated.")
        return _not_demonstrated(
            req, "The posting asks for a degree and the resume does not state one.",
            "The posting asks for a degree. Do you hold one (or equivalent experience it would accept)?",
        )

    known = [d for d in held if d.level is not None]
    meeting = [d for d in known if need is None or d.level >= need]
    if need is not None and not meeting:
        best = max((d.level for d in known), default=None)
        shown = f"a {degrees.NAMES[best]} degree" if best else "a degree whose level it does not state"
        if best is None:
            return RequirementAssessment(
                requirement_id=req.id, status="transferable", resume_evidence=[held[0].sentence],
                explanation=f"The posting asks for a {need_name} degree; the resume names a degree but not its level.",
                relation="degree named, level not stated",
                clarification_question=_q(req, f"The posting asks for a {need_name} degree. What level is your degree?"),
            )
        if equivalent_ok:
            return by_experience(f"The posting asks for a {need_name} degree and the resume shows {shown}.")
        return RequirementAssessment(
            requirement_id=req.id, status="not_demonstrated", resume_evidence=[],
            explanation=(f"The posting asks for a {need_name} degree and the resume shows {shown}, which is a lower "
                         "level. This is not evidence the candidate lacks it, only that the resume does not establish it."),
            clarification_question=_q(req, f"The posting asks for a {need_name} degree. Do you hold one?"),
            relation="",
        )
    candidates = meeting or held               # no level asked: any named degree is a candidate
    if not ask.fields:
        d = candidates[0]
        return RequirementAssessment(
            requirement_id=req.id, status="supported", resume_evidence=[d.sentence],
            explanation=("The resume names a degree at the level asked for." if need
                         else "The resume names a degree; the posting names no level."),
            relation=f"degree level {degrees.NAMES.get(d.level, 'unstated')} meets the ask" if need else "degree stated on the resume",
        )
    matched = [d for d in candidates if degrees.field_matches(ask, d.sentence)]
    if matched:
        return RequirementAssessment(
            requirement_id=req.id, status="supported", resume_evidence=[matched[0].sentence],
            explanation=f"The resume names a degree in {field_label} at the level asked for.",
            relation="degree level and field match",
        )
    if ask.related_ok:
        return RequirementAssessment(
            requirement_id=req.id, status="transferable", resume_evidence=[candidates[0].sentence],
            explanation=(f"The level is met, but the posting asks for {field_label} or a related field and the "
                         "resume's degree field is different or not stated. Whether it counts as related needs review."),
            relation="degree level met, field may be related",
            clarification_question=_q(req, f"The posting asks for a degree in {field_label} or a related field. "
                                           "Is your degree field one they would count?"),
        )
    return RequirementAssessment(
        requirement_id=req.id, status="not_demonstrated", resume_evidence=[],
        explanation=(f"The posting asks for a degree in {field_label}; the resume's degree names a different or no "
                     "field. This is not evidence the candidate lacks it, only that the resume does not establish it."),
        clarification_question=_q(req, f"The posting asks for a degree in {field_label}. Is your degree in that field?"),
        relation="",
    )


def _has_any_experience(resume_text: str) -> bool:
    # The \u2013 branch matches a unicode en dash, which resumes use in date
    # ranges; written as an escape so no literal dash sits in this file.
    return bool(re.search(r"\b(experience|worked|engineer|developer|manager|analyst|lead|"
                          r"20\d\d\s*(?:-|to|\u2013)\s*(?:20\d\d|present))\b", resume_text, re.I))


def _experience_lines(resume_text: str) -> list[str]:
    out = [s for s in sentences(resume_text)
           if re.search(r"\b(20\d\d|worked|led|built|managed|owned|developed|designed)\b", s, re.I)]
    return out[:3]


def rule_assess(resume_text: str, job_text: str) -> dict:
    """Deterministic. Returns a payload dict with `requirements` and
    `assessments` (and no verdict - policy adds that)."""
    if not normalize_ws(resume_text):
        raise AssessmentError("Resume text is empty.")
    requirements = extract_requirements(job_text)
    assessments = [_assess_one(resume_text, req) for req in requirements]
    return {
        "assessor": "rule",
        "assessor_version": RULE_ASSESSOR_VERSION,
        "schema_version": SCHEMA_VERSION,
        "requirements": [_req_dict(r) for r in requirements],
        "assessments": [_assess_dict(a) for a in assessments],
    }


def _req_dict(r) -> dict:
    return {
        "id": r.id, "text": r.text, "importance": r.importance,
        "source_hint": r.source_hint,
        "alternatives": list(getattr(r, "alternatives", []) or []),
        "constraints": dict(getattr(r, "constraints", {}) or {}),
    }


def _assess_dict(a) -> dict:
    return {
        "requirement_id": a.requirement_id,
        "status": a.status,
        "resume_evidence": list(a.resume_evidence),
        "explanation": a.explanation,
        "clarification_question": a.clarification_question,
        "relation": a.relation,
    }
