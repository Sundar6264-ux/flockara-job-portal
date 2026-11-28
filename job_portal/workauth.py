"""Work authorization signals read from a job description (added 2026-09-21).

Many US roles state who can be hired: US citizens only, a security clearance,
no visa sponsorship (which rules out F-1 OPT and STEM OPT), or the opposite,
that sponsorship or OPT candidates are welcome. No ATS exposes this as a field,
so it is read from the description text by the local rules below and stored as
a small bitmask in `postings.work_auth`, computed at ingest (models.row) and
recomputed for the whole store by backfill_work_auth.py.

The rules favour a missed signal over a wrong one, because a wrong flag hides a
real job from someone. Things they deliberately skip, each seen in the real
corpus while calibrating:

* equal opportunity boilerplate ("without regard to ... citizenship status"),
* "company sponsored 401(k)", "executive sponsorship", "sponsored content",
* "background clearance", "line clearance", "medical clearance", "CPT codes",
* "U.S." and "e.g." splitting a sentence in the middle,
* mixed statements ("We do sponsor visas! We cannot sponsor for every role"),
  which keep only the positive reading.

Absence of a flag means only "the description did not say", never "open to all".
"""

from __future__ import annotations

import re

CITIZEN = 1        # US citizenship, green card or "US person" (ITAR, export control) required
CLEARANCE = 2      # security clearance (Secret, TS/SCI, public trust, polygraph)
NO_SPONSOR = 4     # no visa sponsorship now or in the future: F-1 OPT / STEM OPT not accepted
SPONSOR_OK = 8     # sponsorship available, or OPT / STEM OPT / visa transfers welcome
EVERIFY = 16       # the employer participates in E-Verify (a STEM OPT requirement)

LABELS = {
    CITIZEN: "US citizens or green card",
    CLEARANCE: "Clearance required",
    NO_SPONSOR: "No sponsorship",
    SPONSOR_OK: "Sponsors or OPT ok",
    EVERIFY: "E-Verify",
}

# Initialisms with dots (U.S., U.S.A., e.g., i.e.) lose their dots first, so a
# sentence split on "." does not cut "must be a U.S. citizen" in half.
_INITIALISM = re.compile(r"\b(?:[A-Za-z]\.){2,}")
_SPLIT = re.compile(r"(?<=[.!?;:])\s+|\s*[\n\u2022\u25cf\u25aa\u00b7]+\s*|\s+-\s+(?=[A-Z])")
_DASHES = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u00a0": " ",
                         "\u2019": "'", "\u2018": "'"})

_NEG = re.compile(
    r"\b(?:not|no|unable|cannot|can't|won't|wont|never|without|ineligible|unfortunately)\b|n't\b|\bnor\b")
_EEO = re.compile(
    r"regardless|without regard|discriminat|protected|characteristic|equal (?:employment )?opportunit"
    r"|affirmative action|on the basis|basis of|status,|national origin")

_CITIZEN_WORD = re.compile(
    r"\bcitizens?(?:hip)?\b|\bgreen card\b|\bpermanent residen|\bus persons?\b|\bitar\b")
_CITIZEN_REQ = re.compile(
    r"\b(?:must|required?|requires|requirement|only|eligible|limited to|restricted to|mandatory|need to be"
    r"|needs to be|necessary|condition of)\b")
_CITIZEN_NOT = re.compile(r"citizenship canada|refugees and citizenship|permanent residency in (?:one of|the state|a state)")

_CLEARANCE = re.compile(
    r"security clearance|secret clearance|top secret|\bts ?/ ?sci\b|\bsci eligib|polygraph"
    r"|\bpublic trust\b|\b(?:dod|doe|government|federal|us|q-level|l-level) (?:security )?clearance"
    r"|\bactive (?:secret |security |government |dod )?clearance|clearance (?:is )?required"
    r"|\bclearance level\b|\bclearance:\s*(?:active|secret|top|ts|interim)"
    r"|(?:obtain|maintain|possess|hold|eligible for|eligibility for|ability to get) (?:and maintain )?(?:an? )?"
    r"(?:active )?(?:us |dod |government |federal |security |secret )*clearance")
_CLEARANCE_NOT = re.compile(
    r"\b(?:background|medical|line|credit|drug|site|tuberculosis|tb|health|customs|rights|music|ot|or) clearances?\b"
    r"|clearance (?:orders?|sale|price|items?|center)|\b(?:no|not|without|doesn't|does not)\b[^.]{0,25}clearance")

# "sponsor" in its immigration sense only.
_SPONSOR_WORD = re.compile(
    r"\bvisas?\b|\bh-?1b\b|\bstem opt\b|\bf-?1\b|\bimmigration\b|\bsponsor(?:ship|s|ing)?\b")
_SPONSOR_OTHER = re.compile(
    r"(?:executive|event|events|corporate|brand|content|media|marketing|partner|conference|athlete|team|"
    r"title|program|project|business|club|charity|community) sponsor|sponsorships? (?:deliverables|sales|"
    r"packages|revenue|opportunities|and partnerships)|sponsored (?:benefits|401|plan|retirement|insurance|"
    r"content|events?|funds|trainings?|health|medical|programs?)|state-sponsored|nation-state|export licen")
# A yes needs the word itself: "Visa" alone is also a company ("brands like Visa").
_SPONSOR_YES_WORD = re.compile(r"\bsponsor|\bimmigration (?:support|assistance)|\bvisa (?:transfers?|support)|\bh-?1b\b")
_SPONSOR_CONTEXT = re.compile(
    r"\bvisas?\b|h-?1b|\bopt\b|f-?1|immigration|work authori[sz]|employment authori[sz]|authori[sz]ed to work"
    r"|legally|now or in the future|in the future|for this (?:role|position|job)|green card|\bus\b|united states"
    r"|sponsorship (?:is |will be )?(?:available|offered|provided)|foreign|international candidates")
_POSITIVE = re.compile(
    r"\b(?:we|will|can|able to|available|provide[sd]?|offer(?:s|ed)?|support(?:s|ed)?|open to|welcome[sd]?"
    r"|consider(?:ed)?|eligible|transfers?|happy to|sponsor visas|do sponsor)\b")
_QUALIFIED_NEG = re.compile(r"\bevery\b|\beach\b|\ball roles\b|case[- ]by[- ]case|\bcertain\b|\bsome roles\b")
_OPT_TOKEN = re.compile(r"\b(?:STEM OPT|OPT|F-?1)\b")  # case sensitive: "opt in" is not OPT
_EVERIFY = re.compile(r"\be-?verify\b", re.I)


def _sentences(text: str) -> list[str]:
    text = _INITIALISM.sub(lambda m: m.group(0).replace(".", ""), text.translate(_DASHES))
    return [s for s in _SPLIT.split(text) if s and len(s) > 3]


def classify(text: str | None) -> int:
    """Bitmask of the signals above for one description (plain text or HTML
    stripped to text). Pure function of the text, so a backfill converges."""
    if not text:
        return 0
    flags = 0
    negative_sponsor = []
    for raw in _sentences(text[:60000]):
        s = raw.lower()
        if _CITIZEN_WORD.search(s) and _CITIZEN_REQ.search(s) and not _EEO.search(s) and not _CITIZEN_NOT.search(s):
            if not re.search(r"\b(?:not|no)\b[^.]{0,20}(?:required|necessary)", s):
                flags |= CITIZEN
        if _CLEARANCE.search(s) and not _CLEARANCE_NOT.search(s):
            flags |= CLEARANCE
        has_opt = bool(_OPT_TOKEN.search(raw))
        if (_SPONSOR_WORD.search(s) or has_opt) and not _SPONSOR_OTHER.search(s) and not _EEO.search(s):
            # The bare noun counts too: its other senses are excluded just above.
            if _SPONSOR_CONTEXT.search(s) or has_opt or "sponsorship" in s:
                if _NEG.search(s):
                    negative_sponsor.append(s)
                elif (_POSITIVE.search(s) and (_SPONSOR_YES_WORD.search(s) or has_opt)
                      and not re.search(r"\bdo you\b|\bwill you\b|\?", s)):
                    flags |= SPONSOR_OK
    # "We do sponsor visas. We cannot sponsor for every role" is a yes with a
    # caveat, not a no: once a yes exists, only an unqualified refusal counts.
    if negative_sponsor and (not flags & SPONSOR_OK
                             or any(not _QUALIFIED_NEG.search(s) for s in negative_sponsor)):
        flags |= NO_SPONSOR
    if _EVERIFY.search(text):
        flags |= EVERIFY
    return flags


def labels(flags: int | None) -> list[tuple[int, str]]:
    """(bit, label) pairs to show on a job, in a stable order."""
    if not flags:
        return []
    return [(bit, label) for bit, label in LABELS.items() if flags & bit]
