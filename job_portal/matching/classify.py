"""What each job description line IS, and what an "N years" number means (fit engine v2).

Categories:
  hard_eligibility   must hold to be hired at all (age, license to drive, background check,
                     physical demands); never inferred from a resume
  required_skill     a skill or qualification the posting requires
  preferred_skill    a nice to have
  experience         an explicit experience minimum ("5+ years building distributed systems")
  responsibility     a duty of the job. Weak supporting evidence only, NEVER blocking.
  general_description  prose about the role with no ask of the candidate
  company_description  company history, marketing, mission, team blurbs. Excluded.
  benefit            pay, perks, benefits. Excluded.
  legal_work_auth    work authorization, sponsorship, citizenship, export control
  location           on site / hybrid / relocation / based in
  education          degree asks
  certification_clearance  named certifications, licenses, security clearances
  unknown            none of the above

Only required_skill, experience, education, certification_clearance, legal_work_auth,
location and hard_eligibility can ever matter for a verdict; the excluded categories
never reach one.
"""

from __future__ import annotations

import re

from .requirements import extract_requirements

CATEGORIES = ("hard_eligibility", "required_skill", "preferred_skill", "experience", "responsibility",
              "general_description", "company_description", "benefit", "legal_work_auth", "location", "education",
              "certification_clearance", "unknown")
EXCLUDED = frozenset({"general_description", "company_description", "benefit", "unknown"})
CORE = frozenset({"required_skill", "experience", "education", "certification_clearance", "legal_work_auth",
                  "location", "hard_eligibility"})

_WORK_AUTH = re.compile(r"\b(authoriz\w+ to work|work authoriz\w+|sponsor\w*|visa|citizen\w*|green card|permanent resident|"
                        r"itar|ear\b|export control|u\.?s\.? person|e-verify|right to work|eligible to work)", re.I)
_CLEARANCE = re.compile(r"\b(security clearance|clearance (?:required|eligible)|ts/sci|top secret|secret clearance|"
                        r"public trust|polygraph|dod clearance)\b", re.I)
_HARD_ELIG = re.compile(r"\b(\d{2} years of age|years old|valid driver.?s licen[sc]e|background (?:check|investigation)|"
                        r"drug (?:test|screen)|able to lift|lift up to|stand for|pounds|lbs\b|physical demands|"
                        r"reliable transportation|pass a|must be at least \d+)", re.I)
# A licence, certification or registration the candidate must HOLD (not a skill
# about certification processes): a possession cue before the credential word,
# or the credential word directly followed by required / preferred.
_CREDENTIAL = re.compile(
    r"\b(?:active|valid|current|unrestricted|state|must (?:hold|have|possess)|possess(?:es)?)\b[^.;]{0,50}?"
    r"\b(?:licen[sc]e[ds]?|certification|certificate|registration|credential)\b|"
    r"\b(?:licen[sc]e|certification|certificate|registration)\b[^.;]{0,15}?\b(?:required|preferred|a must|needed)\b",
    re.I)
_COMPANY = re.compile(r"(^(?:we are|we're|our (?:mission|company|team|platform|customers)|founded|headquartered|"
                      r"at [A-Z][\w&.\- ]{1,40},|[A-Z][\w&.\- ]{1,40} is (?:a|an|the)\b)|\b(?:leading provider|"
                      r"backed by|fortune \d+|series [a-e]\b|our investors|trusted by|customers include|"
                      r"we (?:help|build|serve|partner)\b|the company\b|mission is)\b)", re.I)
_BENEFIT = re.compile(r"\b(benefits?|401\s?\(?k|pto|paid time off|parental leave|health insurance|dental|vision|"
                      r"stock options|equity|salary|compensation|bonus|perks|wellness|stipend|we offer|you.ll get)\b", re.I)
_CANDIDATE_CUE = re.compile(r"\b(you|your|candidate|applicant|experience|proficien\w*|knowledge|ability|skills?|"
                            r"required|must|should|degree|years?)\b", re.I)
# A duty: starts with an action verb and asks nothing about the candidate's background.
_DUTY_START = re.compile(
    r"^(?:you will |you.ll |will )?(?:manage|collaborate|participate|support|communicate|coordinate|assist|help|"
    r"work (?:with|closely|cross)|partner|drive|own|lead|build|develop|design|implement|maintain|create|deliver|"
    r"ensure|monitor|prepare|review|report|track|identify|analyze|analyse|conduct|provide|serve|represent|"
    r"respond|handle|oversee|plan|execute|contribute|mentor|triage|investigate|write|document|test|deploy|"
    r"operate|run|scale|improve|optimi[sz]e|research|evaluate|troubleshoot|resolve|engage|foster|champion)\b", re.I)
_QUAL_CUE = re.compile(r"\b(experience (?:with|in|building|using|of)|proficien\w+|knowledge of|familiar\w* with|"
                       r"expertise|background in|understanding of|skilled in|fluency|fluent|degree|years?)\b", re.I)


# --- years of experience -----------------------------------------------------

# An experience minimum only in an explicit experience context: the number of
# years must be tied to experience, a skill, or an activity ("5 years of
# Python experience", "3+ years building distributed systems", "at least 7
# years in product management"). Ages, company ages, plans, timelines and
# ranges of dates are not experience asks.
_YEARS_EXP = re.compile(
    r"(?<![\d-])(?P<n>\d{1,2})(?:\s*(?:-|to|\u2013)\s*(?P<hi>\d{1,2}))?\s*\+?\s*(?:years?|yrs?)(?!\s*-)"
    r"(?!\s+(?:of\s+age|old|ago)\b)"
    r"(?P<ctx>(?:\s+of)?(?:\s+(?:professional|relevant|industry|hands-on|progressive|related|combined|recent|"
    r"direct|practical|post-?graduate|full-?time|work|working))*\s+"
    r"(?:experience|exp\b|in\b|with\b|as\b|of\b|building|working|developing|designing|managing|leading|writing|"
    r"running|operating|shipping|delivering|selling|using|doing|programming|coding|supporting|providing|performing))",
    re.I,
)
_NOT_EXPERIENCE = re.compile(r"\b(founded|established|in business|company|plan|roadmap|warranty|contract term|"
                             r"copyright|age|anniversary|history of|over the (?:past|last|next))\b", re.I)


def years_required(text: str) -> int | None:
    """The minimum years of experience a line asks for, or None. Conservative:
    a number with no experience context is not an ask."""
    for m in _YEARS_EXP.finditer(text or ""):
        before = text[max(0, m.start() - 30): m.start()]
        after = text[m.end(): m.end() + 25]
        if _NOT_EXPERIENCE.search(before) or re.match(r"\s*(?:plan|roadmap|ago)\b", after, re.I):
            continue
        n = int(m.group("n"))
        if 0 < n <= 30:
            return n
    return None


def classify(req, *, section: str = "") -> str:
    """Category for one extracted requirement (requirements.Requirement)."""
    t = req.text
    c = req.constraints or {}
    if _CLEARANCE.search(t) or c.get("credential"):
        return "certification_clearance"
    if _WORK_AUTH.search(t):
        return "legal_work_auth"
    if _HARD_ELIG.search(t):
        return "hard_eligibility"
    if _CREDENTIAL.search(t):
        return "certification_clearance"
    if c.get("degree"):
        return "education"
    if c.get("location"):
        return "location"
    if _COMPANY.search(t) and not _QUAL_CUE.search(t):
        return "company_description"
    if _BENEFIT.search(t) and not _CANDIDATE_CUE.search(t):
        return "benefit"
    if years_required(t) is not None:
        return "experience"
    if req.importance == "preferred":
        return "preferred_skill"
    duty = bool(_DUTY_START.match(t.lstrip("-*• ")))
    if req.importance == "core_responsibility" or (duty and not _QUAL_CUE.search(t)):
        return "responsibility" if (duty or req.source_hint == "responsibility") else (
            "required_skill" if _QUAL_CUE.search(t) else "responsibility")
    if req.importance == "explicit_required":
        return "required_skill" if (_QUAL_CUE.search(t) or not duty) else "responsibility"
    if req.importance == "unclear":
        return "unknown"
    return "general_description" if not _CANDIDATE_CUE.search(t) else "required_skill"


def extract(job_text: str) -> list[dict]:
    """Every extracted line with its category and the facts the verdict needs."""
    out = []
    for r in extract_requirements(job_text):
        cat = classify(r)
        out.append({
            "id": r.id,
            "text": r.text,
            "importance": r.importance,
            "category": cat,
            "alternatives": list(r.alternatives or []),
            "constraints": dict(r.constraints or {}),
            "years": years_required(r.text),
        })
    return out
