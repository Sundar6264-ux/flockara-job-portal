"""Turn a job description into a list of individually assessable requirement
statements, each keeping its original wording, plus the structured facts a
deterministic parser can pull from that wording: OR-alternatives, a years
minimum, a named credential, a degree ask, a location/onsite constraint.

Fully local and rule-based. It does not judge fit and it does not call a
model. What it cannot parse cleanly it leaves as plain text under a single
`explicit_required` (or `unclear`) statement, and the downstream policy leans
on `needs_clarification` rather than guessing.

Two ways a line becomes a requirement:
  1. it sits under a requirements / qualifications header (until the next
     header or a blank line), or
  2. it carries a requirement cue anywhere - "N years", "experience with",
     "must / should / ability to", "bachelor's / degree", "certification /
     license / clearance", "you'll / we're looking for", or a leading bullet.
"""

from __future__ import annotations

import re

from .schemas import Requirement

# --- line-level cues ----------------------------------------------------

# A bare "requirements" is deliberately NOT a cue: "Translating business
# requirements into configuration" is a responsibility, and a "Basic
# Requirements:" heading is handled as a heading. Only an inline label at the
# start of the line ("Requirements: 5 years of Python") counts.
_REQUIRED_CUE = re.compile(
    r"(?:\b(required|must have|must be|must currently|minimum|at least|"
    r"you (?:will|'ll|should|must) (?:have|be|hold|bring)|we (?:require|expect|need)|"
    r"essential|mandatory|non-negotiable|need to (?:have|be)|(?:role|position|job|this) requires)\b|^\s*requirements?\s*:)",
    re.I,
)
_PREFERRED_CUE = re.compile(
    r"\b(preferred|nice to have|nice-to-have|bonus points?|a bonus|a plus|plus if|"
    r"desirable|would be great|ideally|not required but)\b",
    re.I,
)
# Softer cues: enough to treat a line as a requirement even with no "required"
# word and no section header. This is what lets real prose JDs parse.
_SOFT_CUE = re.compile(
    r"(\b\d+\s*\+?\s*(?:years?|yrs?)\b"
    r"|\b(?:experience|expertise|proficien\w+|familiar\w*|hands-on|working knowledge|"
    r"solid (?:understanding|grasp)|deep knowledge|track record)\b\s+(?:with|in|of|building|of building)"
    r"|\bexperience\s+on\b|\bexposure\s+to\b"
    r"|\b(?:bachelor\w*|master\w*|ph\.?d|b\.?s\.?|m\.?s\.?|bsc|msc|degree in|degree or)\b"
    r"|\b(?:certification|certified|certificate|licen[sc]e[ds]?|clearance|accreditation)\b"
    r"|\b(?:ability to|able to|proven ability|comfortable (?:with|working))\b"
    r"|\bthe ideal candidate\b|\byou (?:have|bring|are)\b|\bwe(?:'re| are) looking for\b)",
    re.I,
)
# "required qualifications"/"minimum requirements" added 2026-09-11 (a live
# QA audit found both headings falling through this list): neither matched
# here, so the line never got consumed as a header - it fell to the
# requirement-cue checks below instead, where _REQUIRED_CUE's bare
# "required"/"requirements" alternative fired on it, turning the HEADING
# ITSELF into its own spurious explicit_required requirement.
_SECTION_HEADER = re.compile(
    r"^\s*(what you.{0,4}ll (?:do|need|bring)|what we.{0,4}re looking for|requirements|"
    r"minimum requirements|qualifications|must haves?|"
    r"preferred qualifications|required qualifications|nice to haves?|"
    r"about you|basic qualifications|minimum qualifications|responsibilities|"
    r"who you are|what you.{0,4}ll need to succeed|skills (?:and|&) experience)\s*:?\s*$",
    re.I,
)
_BULLET = re.compile(r"^\s*[-*•·◦‣⁃>]+\s+")

# --- what is not a requirement -------------------------------------------
#
# Real bug (2026-09-19 audit): pay and perk lines, section headings and
# responsibility prose were extracted as requirements because "bonus",
# "minimum", "preferred" and "requirements" are also requirement cues. A
# heading like "Basic Requirements:" became its own explicit_required statement
# that no resume can ever evidence, and explicit_required blocks a verdict.

# Pay, perks and posting logistics. Deliberately narrow (dollar amounts, sign
# on and signing bonuses, pay ranges, a few named perks, benefit pitches of the
# form "Name: Enjoy ..."): bare words like "compensation" or "benefits" are
# left alone because "experience with compensation analysis" is a real HR
# requirement.
_NON_REQUIREMENT_LINE = re.compile(
    r"(\b(?:sign[- ]?on|signing|relocation) (?:bonus|incentive|assistance)\b|\bsign[- ]?on bonus\b"
    r"|\b(?:pay|salary|hourly) (?:range|rate|scale)\b"
    r"|^\s*(?:minimum|maximum|starting)?\s*(?:pay|salary|compensation)\s*:?\s*$"
    r"|\b(?:401\s?\(?k\)?|dental|paid time off|pto|parental leave|tuition reimbursement)\b"
    r"|\bposted until filled\b|\bposting period\b|\bequal opportunity\b"
    r"|\breasonable accommodations?\b|\bdisabilit\w+|\bveteran status\b|\bprotected (?:class|status)\b"
    r"|\bsexual orientation\b|\b(?:scams?|phishing)\b|@[\w-]+\.(?:com|org|net)\b"
    r"|^[A-Za-z][\w &/'\u2019-]{1,30}:\s*(?:enjoy|benefit from|receive|get|earn|access|take advantage)\b)",
    re.I,
)
# A dollar amount alone marks pay ("$5,000 Sign On Bonus"), but only when the
# line says nothing else about the candidate: "20+ years of experience managing
# projects valued at $100M" is a real requirement that happens to contain one.
_MONEY = re.compile(r"\$\s?\d")
# A line that genuinely binds the candidate keeps its place even if it also
# mentions money ("Must accept the posted $22 hourly rate").
_BINDING = re.compile(r"\b(?:must|shall|required to|is required|are required|requires)\b", re.I)

_HEADING_TEXT = re.compile(r"^[^.!?]{2,70}$")
# Unpunctuated short lines that are headings by their last words.
_HEADING_TAIL = re.compile(
    r"(?:\b(?:requirements|qualifications|responsibilities|duties|functions|benefits|perks|registrations|competencies)"
    r"|\bfunctions\s*/\s*\w+"
    r"|\bskills\s*(?:&|and)\s*experience"
    r"|\bwhat you (?:will|.ll) (?:be )?(?:do|doing|need|bring|have))\s*:?\s*$",
    re.I,
)
# Heading phrasings that mean "nice to have" without using a preferred word.
_PREFERRED_HEADING = re.compile(r"\b(?:love it if|would love|also love|extra credit|bonus points?)\b", re.I)
_IGNORED_SECTION = re.compile(
    r"\b(?:benefits?|perks|compensation|salary|pay|what we offer|why (?:join|work)|"
    r"about (?:us|the company)|equal opportunity|how to apply)\b",
    re.I,
)
_RESPONSIBILITY_SECTION = re.compile(
    r"\b(?:responsibilit\w+|duties|functions|what you.{0,4}ll (?:be )?do(?:ing)?|what will you (?:be )?do(?:ing)?|"
    r"what you (?:will|.ll) (?:be )?doing|day to day|your role|the role)\b",
    re.I,
)


# Headings that carry a requirement cue word and so used to become requirements
# themselves (2026-09-21, seen on real postings): a short question ("WHAT DO WE
# EXPECT FROM YOU?", "Who are you?"), a bare cue phrase ("YOU SHOULD HAVE",
# "You bring:"), or a short all caps line. None of these carry a skill; the
# lines under them do. A question with a digit in it is left alone ("Do you
# have 5+ years of Python?" is a real ask).
_QUESTION_HEADING = re.compile(r"^(?:what|who|why|how|where|are|do|is|can|will)\b[^.!\d]{0,90}\?\s*$", re.I)
_BARE_HEADING = re.compile(
    r"^(?:you (?:should|will|must|would|'ll) (?:have|bring|be|need)|you have|you bring|you are|your profile|about you|"
    r"who you are|what you bring|what we(?:'re| are) looking for|what we need|what we expect(?: from you)?|"
    r"must[- ]haves?|nice[- ]to[- ]haves?|ideally,? you (?:have|bring)|bonus points?|skills|experience)\s*:?\s*$",
    re.I,
)


_CAPS_HEADING_NOUN = re.compile(r"\b(?:QUALIFICATIONS?|SKILLS|EXPERIENCE|REQUIREMENTS?|RESPONSIBILITIES|PROFILE|"
                                r"BACKGROUND|COMPETENCIES)\b")


# Timeline plan headings ("KEY OUTCOMES BY 1 YEAR", "BY 1 YEAR...", "In your first
# 90 days", "Within 6 months"). They carry a number, so the digit rule below
# cannot see them; matched only as a short line that is nothing but the
# timeline phrase, so "5+ years of experience" is never caught.
_TIMELINE_HEADING = re.compile(
    r"^(?:key outcomes |what success looks like |success )?(?:by|within|after|in (?:your|the) first)\s+\d{1,3}\s*"
    r"(?:days?|weeks?|months?|years?)(?:\s+(?:and beyond|in the role|on the job))?\s*(?:\.\.\.|\u2026|:)?\s*$",
    re.I,
)


def _all_caps_heading(line: str) -> bool:
    """A short all caps line with no digits. An ending ellipsis ("BONUS POINTS
    IF...") is still a heading; commas only count with a heading noun, so a
    terse "AWS, GCP, SQL" line stays a requirement."""
    t = re.sub(r"(?:\.\.\.|\u2026)\s*$", "", line.rstrip())
    letters = [ch for ch in t if ch.isalpha()]
    if not (len(letters) >= 6 and all(ch.isupper() for ch in letters) and len(t.split()) <= 8):
        return False
    if any(ch.isdigit() for ch in t) or t.endswith("."):
        return False
    return "," not in t or bool(_CAPS_HEADING_NOUN.search(t))


def _heading_section(line: str) -> str | None:
    """The section a heading line opens ("required", "preferred",
    "responsibility", or "ignore" for benefits and company blurbs), or None
    if the line is not a heading."""
    is_heading = bool(_SECTION_HEADER.match(line))
    words = len(line.split())
    if not is_heading and not _BULLET.match(line) and (
            (_QUESTION_HEADING.match(line) and words <= 12) or _BARE_HEADING.match(line) or _all_caps_heading(line)
            or _TIMELINE_HEADING.match(line)):
        is_heading = True
    if not is_heading and _HEADING_TEXT.match(line) and words <= 9 and not _BULLET.match(line):
        if line.rstrip().endswith(":"):
            is_heading = True
        elif words <= 8 and not any(c.isdigit() for c in line) and _HEADING_TAIL.search(line):
            is_heading = True
    if not is_heading:
        return None
    label = line.lower()
    if _PREFERRED_CUE.search(label) or _PREFERRED_HEADING.search(label):
        return "preferred"
    if _IGNORED_SECTION.search(label) and not _REQUIRED_HEADING_WORDS.search(label):
        return "ignore"
    if _RESPONSIBILITY_SECTION.search(label):
        return "responsibility"
    return "required"


# "Pay and qualifications" style headings that are still about the candidate.
_REQUIRED_HEADING_WORDS = re.compile(r"\b(?:requirements?|qualifications?|skills|experience)\b", re.I)

_MAX_REQUIREMENTS = 30
_MIN_LEN = 10
_MAX_LEN = 400


def _importance_of(line: str, section: str) -> str:
    if _PREFERRED_CUE.search(line):
        return "preferred"
    if _REQUIRED_CUE.search(line):
        return "explicit_required"
    if section == "preferred":
        return "preferred"
    if section == "responsibility":
        return "core_responsibility"
    if section == "required":
        return "explicit_required"
    # A soft-cue line with no "required"/"preferred" word and no section: real,
    # but its bindingness is unstated.
    return "core_responsibility" if _SOFT_CUE.search(line) else "unclear"


# --- structured facts inside one requirement --------------------------

# "at least 18 years of age" / "21 years old" is an age rule, not experience.
_YEARS_RE = re.compile(r"\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b(?!\s+(?:of\s+age|old)\b)", re.I)
_DEGREE_RE = re.compile(
    r"\b(bachelor\w*|master\w*|ph\.?\s?d|b\.?s\.?c?|m\.?s\.?c?|bsc|msc|"
    r"undergraduate degree|graduate degree|advanced degree|degree in|college degree|"
    r"high school|ged|associate'?s? degree|doctorate)\b",
    re.I,
)
_DEGREE_ESCAPE_RE = re.compile(
    r"\bor\s+(?:equivalent|relevant|related|comparable)\s+(?:experience|work|background|training)\b", re.I,
)
_CREDENTIAL_RE = re.compile(
    r"\b(pmp|cpa|cfa|cissp|ccna|ccnp|aws certified[\w\s]*|azure certified[\w\s]*|"
    r"security\+|pe licen[sc]e|rn licen[sc]e|bar (?:admission|licen[sc]e)|"
    r"(?:security )?clearance|[a-z]{2,6} certification|certified [a-z][a-z ]{2,30})\b",
    re.I,
)
_LOCATION_RE = re.compile(
    r"\b(on-?site(?: in [a-z][a-z .,'-]+?)?|in-office|in office|hybrid|"
    r"based in [a-z][a-z .,'-]+?|located in [a-z][a-z .,'-]+?|"
    r"must (?:live|reside|be based) [a-z][a-z .,'-]+?|relocat\w+|"
    r"work from (?:our )?[a-z]+ office|[0-9]+ days? (?:in|per week in) (?:the )?office)"
    r"(?=[.,;:]|\s(?:is|and|with|for|to)\b|$)",
    re.I,
)
_ALT_SPLIT_RE = re.compile(r"\s*(?:,\s*or\s+|\s+or\s+|/)\s*", re.I)
# The noun phrase that carries an "or": grab up to a few words on each side.
#
# Real bug (found in the 2026-09-11 job-matching audit): "or" here had no
# word boundary. The left group is greedy, so on a phrase like "experience
# as Python for building scalable systems" it first grabs "as Python for",
# fails to find "or"/"/" right after (next char is a space then "building"),
# and backtracks character-by-character - not word-by-word - through its own
# trailing quantifier. That backtracking walks straight into the "or" that's
# already sitting inside "for", stopping at "as Python f" | "or" | "building
# scalable systems" and producing exactly the truncated alternatives the
# audit saw ("Responsible f", "as Python f", "or MATLAB f"). The same
# unbounded match also fires on ANY word ending in "or" followed by
# whitespace - "Senior Python Developer" alone extracts a spurious ["Seni",
# "Python Developer"] alternative pair with no real "or" in the sentence at
# all. \b on both sides of "or" (already implicit after "/", a non-word
# char) closes both: it requires an actual word/non-word transition, which
# "for"'s embedded "or" and "senior"'s trailing "or" never have.
_ALT_CONTEXT_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+#.\-]*(?:\s+[A-Za-z][A-Za-z0-9+#.\-]*){0,2})"
    r"\s*(?:,\s*)?(?:\bor\b|/)\s+"
    r"([A-Za-z][A-Za-z0-9+#.\-]*(?:\s+[A-Za-z][A-Za-z0-9+#.\-]*){0,2})",
    re.I,
)
_STOP_ALT = {"experience", "the", "a", "an", "years", "year", "with", "in", "of", "and",
             "knowledge", "proficiency", "proficient", "familiarity", "familiar",
             "background", "skills", "skill", "is", "are", "required", "preferred",
             "strong", "solid", "deep", "hands-on", "expertise", "using", "use",
             "working", "work", "plus", "must", "have", "has", "understanding"}


def _trim_filler(phrase: str) -> str:
    """Strip leading/trailing filler words from an alternative phrase so
    'experience with Python' -> 'Python' and 'Java is required' -> 'Java'."""
    toks = phrase.split()
    while toks and toks[0].lower().strip(".,;:") in _STOP_ALT:
        toks.pop(0)
    while toks and toks[-1].lower().strip(".,;:") in _STOP_ALT:
        toks.pop()
    return " ".join(toks).strip(".,;: ")


def _parse_alternatives(text: str) -> list[str]:
    """Best-effort OR-group. 'Python or Java' -> ['Python', 'Java'];
    'AWS, Azure, or GCP' -> ['AWS','Azure','GCP']; 'degree or equivalent
    experience' -> ['degree', 'equivalent experience']. Empty when there is no
    'or'/'/' choice."""
    m = _ALT_CONTEXT_RE.search(text)
    if not m:
        return []
    left, right = _trim_filler(m.group(1)), _trim_filler(m.group(2))
    # widen to catch a preceding comma list ("AWS, Azure, or GCP")
    pre = text[: m.start(1)]
    lead = re.findall(r"([A-Za-z][A-Za-z0-9+#.\-]+)\s*,\s*", pre)
    parts = [_trim_filler(p) for p in (lead + [left, right]) if p and p.strip()]
    parts = [p for p in parts if p and p.lower() not in _STOP_ALT and len(p) > 1]
    # dedupe, keep order
    seen: set[str] = set()
    out = []
    for p in parts:
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out if len(out) >= 2 else []


def _parse_constraints(text: str) -> dict:
    c: dict = {}
    ym = _YEARS_RE.search(text)
    if ym:
        c["years"] = int(ym.group(1))
    if _DEGREE_RE.search(text):
        c["degree"] = True
        c["degree_or_equivalent"] = bool(_DEGREE_ESCAPE_RE.search(text))
    cm = _CREDENTIAL_RE.search(text)
    if cm:
        c["credential"] = cm.group(0).strip()
    lm = _LOCATION_RE.search(text)
    if lm:
        c["location"] = lm.group(0).strip()
    return c


def extract_requirements(job_text: str) -> list[Requirement]:
    """Best-effort, conservative, deterministic. Never returns an empty list."""
    out: list[Requirement] = []
    section = ""

    for raw in (job_text or "").splitlines():
        line = raw.strip()
        if not line:
            section = ""
            continue

        opened = _heading_section(line)
        if opened is not None:
            section = opened
            continue

        if section == "ignore":
            continue

        bulleted = bool(_BULLET.match(line))
        clean = _BULLET.sub("", line).strip()
        if not _BINDING.search(clean) and (
                _NON_REQUIREMENT_LINE.search(clean)
                or (_MONEY.search(clean) and not _SOFT_CUE.search(clean) and not _REQUIRED_CUE.search(clean))):
            continue
        min_len = 2 if bulleted else _MIN_LEN
        if not (min_len <= len(clean) <= _MAX_LEN):
            if len(clean) > _MAX_LEN:
                section = ""
            continue

        hard_cue = bool(_REQUIRED_CUE.search(clean) or _PREFERRED_CUE.search(clean))
        soft_cue = bool(_SOFT_CUE.search(clean))
        in_section = section in ("required", "preferred", "responsibility") and (
            bulleted or hard_cue or soft_cue or _looks_terse(clean))
        if not (hard_cue or soft_cue or in_section):
            if section and not bulleted:
                section = ""
            continue

        out.append(Requirement(
            id=str(len(out) + 1),
            text=clean,
            importance=_importance_of(clean, section),
            source_hint=section or ("bullet" if bulleted else "inline"),
            alternatives=_parse_alternatives(clean),
            constraints=_parse_constraints(clean),
        ))
        if len(out) >= _MAX_REQUIREMENTS:
            break

    if not out:
        out.append(Requirement(
            id="1",
            text="This posting does not state its requirements in a form this local parser can read line by line.",
            importance="unclear",
        ))
    return out


def _looks_terse(line: str) -> bool:
    return len(line) <= 180 and line.count(".") <= 1
