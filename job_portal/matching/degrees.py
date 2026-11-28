"""Degree levels and fields, read deterministically from a requirement line and
from resume text.

Levels, low to high: high_school < associate < bachelor < master < doctorate.
A held degree satisfies a requirement when its level is at least the lowest
level the requirement accepts ("Bachelor's or Master's" accepts a bachelor).
A lower degree never satisfies a higher requirement. When the requirement
names a field ("in Computer Science"), the held degree must name that field
too; "or a related field" (and similar) relaxes that to a question, never a
silent pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .textutil import sentences, token_set

LEVELS = {"high_school": 1, "associate": 2, "bachelor": 3, "master": 4, "doctorate": 5}
NAMES = {1: "high school", 2: "associate", 3: "bachelor's", 4: "master's", 5: "doctorate"}

# Long forms are unambiguous anywhere. Short forms (BS, MS, BA, MBA, B.S.) are
# only trusted with degree context around them, so "MS Office" in a skills
# line is never read as a master's degree. "graduate degree" cannot match
# inside "undergraduate" because of the word boundary.
_LONG: tuple[tuple[int, str], ...] = (
    (5, r"\bph\.?\s?d\b|\bdoctor(?:ate|al) degree\b|\bdoctorate\b"),
    # A bare "master" is not a degree ("Scrum Master", "master data"): only
    # "master's", "masters", "master of", "master degree".
    (4, r"\bmaster(?:'s|s|\u2019s)\b|\bmaster of\b|\bmaster degree\b|\bgraduate degree\b|\badvanced degree\b"
        r"|\bpost-?graduate degree\b"),
    (3, r"\bbachelor(?:'s|s|\u2019s)?\b(?!\s+party)|\bundergraduate degree\b|\b(?:4|four)[- ]year degree\b|\bcollege degree\b"
        r"|\buniversity degree\b"),
    (2, r"\bassociate'?s? degree\b|\bassociate of (?:arts|science|applied)\b"),
    (1, r"\bhigh school\b|\bged\b|\bsecondary school\b"),
)
_SHORT: tuple[tuple[int, str], ...] = (
    (5, r"\bd\.?sc\b|\bed\.?d\b"),
    (4, r"\bm\.\s?s\.?|\bms\b|\bm\.?sc\b|\bmba\b|\bm\.?eng\b|\bm\.?tech\b|\bm\.a\."),
    (3, r"\bb\.\s?s\.?|\bbs\b|\bb\.?sc\b|\bb\.a\.|\bba\b|\bb\.?eng\b|\bb\.?tech\b"),
    (2, r"\ba\.a\.s?\b"),
)
_LONG_RES = tuple((lvl, re.compile(p, re.I)) for lvl, p in _LONG)
_SHORT_RES = tuple((lvl, re.compile(p, re.I)) for lvl, p in _SHORT)
_CONTEXT_WORDS = re.compile(r"\b(?:degree|diploma|education|university|college|institute|school|graduated|major)\b", re.I)
# Case sensitive on purpose: "BS in Computer Science", "B.S., Physics".
_CONTEXT_FIELD = re.compile(r"\b(?:in|of)\s+[A-Z][a-z]|^\s*[A-Z]\.?[A-Z]\.?[A-Z]?\.?\s*,")


def levels_in(text: str, *, degree_context: bool = False) -> set[int]:
    """Levels a text names. Short forms count only when `degree_context` is
    already known (a requirement line the extractor tagged as a degree ask) or
    the text itself carries degree context."""
    t = text or ""
    found = {lvl for lvl, rx in _LONG_RES if rx.search(t)}
    if degree_context or found or _CONTEXT_WORDS.search(t) or _CONTEXT_FIELD.search(t):
        found |= {lvl for lvl, rx in _SHORT_RES if rx.search(t)}
    return found


def required_level(text: str) -> int | None:
    """Lowest level the requirement accepts, or None when it names no level
    (a bare "degree in X")."""
    found = levels_in(text, degree_context=True)
    return min(found) if found else None


_FIELD_RE = re.compile(
    r"\b(?:degree|diploma|bachelor'?s?|master'?s?|ph\.?\s?d|b\.?s\.?c?|m\.?s\.?c?|bs|ms|ba|mba)\b[^.;:]*?\b(?:in|of)\s+"
    r"([A-Za-z][A-Za-z &,/()\-]{1,160})",
    re.I,
)
_RELATED_RE = re.compile(r"\b(?:related|relevant|similar|equivalent|comparable|quantitative|technical|stem)\b"
                         r"(?:\s+\w+){0,2}?\s*(?:field|discipline|area|subject|major|degree)s?\b|\bstem\b"
                         r"|\bor (?:a |an )?(?:closely )?(?:related|relevant|similar|comparable)\b", re.I)
_FIELD_STOP = {"a", "an", "the", "or", "and", "related", "relevant", "similar", "equivalent", "comparable", "field",
               "fields", "discipline", "area", "subject", "major", "degree", "preferred", "required", "etc", "other",
               "technical", "quantitative", "experience", "equivalent", "practical", "plus", "stem", "such", "as"}


# Field abbreviations expanded on both sides before comparing.
_FIELD_ABBREV = {"cs": "computer science", "cse": "computer science engineering", "ee": "electrical engineering",
                 "ece": "electrical computer engineering", "it": "information technology", "mis": "management information systems"}


def _field_tokens(text: str) -> set[str]:
    expanded = re.sub(r"\b[A-Za-z]{2,3}\b", lambda m: _FIELD_ABBREV.get(m.group(0).lower(), m.group(0))
                      if m.group(0).isupper() else m.group(0), text or "")
    return token_set(expanded)


@dataclass
class FieldAsk:
    fields: list[set[str]]      # each field as its significant tokens
    labels: list[str]           # the fields as written, for questions
    related_ok: bool            # "or a related field" and similar


def required_fields(text: str) -> FieldAsk:
    m = _FIELD_RE.search(text or "")
    related = bool(_RELATED_RE.search(text or ""))
    if not m:
        return FieldAsk([], [], related)
    chunk = re.split(r"\b(?:or equivalent|with|and \d|preferred|required|from an?|is|are)\b", m.group(1), maxsplit=1)[0]
    parts = re.split(r"\s*(?:,|/|\bor\b|\band\b)\s*", chunk)
    fields, labels = [], []
    for p in parts:
        toks = {t for t in _field_tokens(p) if t not in _FIELD_STOP}
        if toks:
            fields.append(toks)
            labels.append(" ".join(p.split()))
    return FieldAsk(fields, labels, related)


@dataclass
class HeldDegree:
    level: int | None           # None: a degree is named but its level cannot be read
    sentence: str


_DEGREE_WORD = re.compile(r"\b(?:degree|diploma|education)\b", re.I)


def resume_degrees(resume_text: str) -> list[HeldDegree]:
    """Every resume sentence that names a degree, with the highest level it
    states. A sentence mentioning expiry-style disclaimers is not special
    cased here; degrees do not lapse."""
    out = []
    parts = sentences(resume_text)
    for i, s in enumerate(parts):
        # "B.S. in Computer Science" is split at the abbreviation's period by
        # the shared splitter; rejoin an obvious continuation. The joined text
        # is still a verbatim span of the resume, so citations stay valid.
        if i + 1 < len(parts) and re.search(r"\b[A-Za-z]\.[A-Za-z]{1,3}\.$", s) and re.match(r"(?:in|of)\s", parts[i + 1]):
            s = s + " " + parts[i + 1]
        elif i > 0 and re.match(r"(?:in|of)\s", s) and re.search(r"\b[A-Za-z]\.[A-Za-z]{1,3}\.$", parts[i - 1]):
            continue
        found = levels_in(s)
        if found:
            out.append(HeldDegree(max(found), s))
        elif _DEGREE_WORD.search(s) and re.search(r"\b(?:in|of)\s+[A-Z]", s):
            out.append(HeldDegree(None, s))
    return out


def field_matches(ask: FieldAsk, sentence: str) -> bool:
    toks = _field_tokens(sentence)
    return any(f <= toks for f in ask.fields)
