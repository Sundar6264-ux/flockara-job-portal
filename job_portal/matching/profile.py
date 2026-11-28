"""The canonical candidate profile: one deterministic view of a person, built
from the structured resume JSON Tailorbird already produces
(`tailorbird-web/app/resume_parser.py`, the same shape every stored master
resume uses). This is not a second resume parser. It never reads a PDF and
never calls a model; it only reorganizes and normalizes fields that are
already structured.

Two halves, kept apart on purpose so nothing inferred can pass for a fact:

* `explicit` - copied from the resume as written: contact location, summary,
  every listed skill, each role's title/company/dates, education, certifications.
* `inferred` - derived by local rules, each item carrying its `basis`:
  normalized skill names (normalize.py), title families and stated seniority,
  total experience from parseable date ranges, per-skill years where a skill is
  named inside a dated role, and an overall seniority level with the reason.

Anything that cannot be established stays absent or None. Unparseable dates are
counted, not guessed. A skill with no dated role behind it gets no years.

Also here: `profile_text()`, the plain-text rendering the requirement assessor
reads. It keeps the resume's own words and puts listed skills on "Skills:" lines
(which `assessment._is_listing` treats as a list, so they earn `transferable`,
never `supported`) and role bullets on their own lines (described work).
"""

from __future__ import annotations

import json
import re
from datetime import date

from . import normalize
from .textutil import normalize_ws, sha256_text, token_set

PROFILE_SCHEMA_VERSION = "1"

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_PRESENT_RE = re.compile(r"\b(present|current|now|today|ongoing)\b", re.I)
_YM_RE = re.compile(r"\b((?:19|20)\d{2})[-/.](\d{1,2})\b")
_MY_RE = re.compile(r"\b(\d{1,2})[-/.]((?:19|20)\d{2})\b")
_MONTH_NAME_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*,?\s*((?:19|20)\d{2})\b", re.I)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


# --- small field readers that tolerate the shapes seen in real data -------------

def _s(value) -> str:
    return normalize_ws(str(value)) if value is not None else ""


def _first(d: dict, *keys) -> str:
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if v:
            return _s(v)
    return ""


def _bullets(role: dict) -> list[str]:
    raw = role.get("bullets") or role.get("highlights") or role.get("responsibilities") or []
    if isinstance(raw, str):
        raw = [raw]
    return [_s(b) for b in raw if _s(b)]


def listed_skills(resume: dict) -> list[str]:
    """Every skill string exactly as listed, across the shapes in use:
    {category: [..]} (the parser's shape), [{name, keywords}] (JSON Resume),
    a flat list, or a comma separated string."""
    raw = resume.get("skills")
    out: list[str] = []
    if isinstance(raw, dict):
        for items in raw.values():
            if isinstance(items, str):
                out += normalize.split_skill_list(items)
            elif isinstance(items, list):
                for item in items:
                    out += normalize.split_skill_list(item) if isinstance(item, str) else []
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                out += normalize.split_skill_list(item)
            elif isinstance(item, dict):
                for kw in item.get("keywords") or []:
                    if isinstance(kw, str):
                        out += normalize.split_skill_list(kw)
                if not item.get("keywords") and item.get("name"):
                    out += normalize.split_skill_list(item["name"])
    elif isinstance(raw, str):
        out += normalize.split_skill_list(raw)
    seen, uniq = set(), []
    for s in out:
        key = s.lower()
        if s and key not in seen:
            seen.add(key)
            uniq.append(s)
    return uniq


# --- dates ---------------------------------------------------------------

def parse_month(value, *, today: date | None = None) -> tuple[int, int] | None:
    """(year, month) from the date formats resumes use, or None. A bare year
    reads as January of that year for a start date; callers decide how to treat
    that imprecision. "Present" reads as today."""
    text = _s(value)
    if not text:
        return None
    if _PRESENT_RE.search(text):
        t = today or date.today()
        return (t.year, t.month)
    m = _YM_RE.search(text)
    if m and 1 <= int(m.group(2)) <= 12:
        return (int(m.group(1)), int(m.group(2)))
    m = _MONTH_NAME_RE.search(text)
    if m:
        return (int(m.group(2)), _MONTHS[m.group(1).lower()[:3]])
    m = _MY_RE.search(text)
    if m and 1 <= int(m.group(1)) <= 12:
        return (int(m.group(2)), int(m.group(1)))
    m = _YEAR_RE.search(text)
    if m:
        return (int(m.group(1)), 1)
    return None


def _month_index(ym: tuple[int, int]) -> int:
    return ym[0] * 12 + (ym[1] - 1)


def _role_span(role: dict, today: date | None) -> tuple[int, int] | None:
    start = parse_month(_first(role, "start_date", "startDate", "start"), today=today)
    end_raw = _first(role, "end_date", "endDate", "end")
    end = parse_month(end_raw, today=today) if end_raw else None
    if start is None or end is None:
        return None
    a, b = _month_index(start), _month_index(end)
    if b < a:
        return None
    return (a, b + 1)   # half open, so a one-month role counts as one month


def _merged_months(spans: list[tuple[int, int]]) -> int:
    total, cur = 0, None
    for a, b in sorted(spans):
        if cur is None or a > cur[1]:
            if cur:
                total += cur[1] - cur[0]
            cur = [a, b]
        else:
            cur[1] = max(cur[1], b)
    if cur:
        total += cur[1] - cur[0]
    return total


# --- the profile -----------------------------------------------------------

def profile_version(resume: dict, preferences: dict | None = None) -> str:
    blob = json.dumps({"v": PROFILE_SCHEMA_VERSION, "resume": resume, "prefs": preferences or {}},
                      sort_keys=True, ensure_ascii=False, default=str)
    return sha256_text(blob)


def build_profile(resume: dict, preferences: dict | None = None, *, today: date | None = None) -> dict:
    """The canonical profile for one structured resume. Pure: same input, same
    output (except `today`, which only resolves "Present")."""
    if not isinstance(resume, dict):
        raise ValueError("resume must be a JSON object")
    contact = resume.get("contact") or resume.get("basics") or {}
    location = contact.get("location") if isinstance(contact, dict) else ""
    if isinstance(location, dict):
        location = ", ".join(_s(location.get(k)) for k in ("city", "region", "countryCode") if location.get(k))

    roles = [r for r in (resume.get("experience") or resume.get("work") or []) if isinstance(r, dict)]
    experience, spans, unparsed = [], [], 0
    role_records = []
    for r in roles:
        title = _first(r, "title", "position", "role")
        company = _first(r, "company", "name", "organization")
        start, end = _first(r, "start_date", "startDate", "start"), _first(r, "end_date", "endDate", "end")
        span = _role_span(r, today)
        if span:
            spans.append(span)
        else:
            unparsed += 1
        bullets = _bullets(r)
        experience.append({"title": title, "company": company, "location": _first(r, "location"),
                           "start": start, "end": end, "bullet_count": len(bullets)})
        role_records.append((title, span, bullets))

    education = []
    for e in resume.get("education") or []:
        if isinstance(e, dict):
            education.append({
                "institution": _first(e, "institution", "school", "university"),
                "degree": _first(e, "degree", "studyType"),
                "field": _first(e, "field_of_study", "area", "field", "major"),
                "end": _first(e, "end_date", "endDate", "end", "graduation"),
            })
    certifications = []
    for c in resume.get("certifications") or []:
        if isinstance(c, dict):
            certifications.append({"name": _first(c, "name", "title"), "issuer": _first(c, "issuer", "authority"),
                                   "date": _first(c, "date", "issued")})
        elif _s(c):
            certifications.append({"name": _s(c), "issuer": "", "date": ""})

    skills_listed = listed_skills(resume)

    # normalized skills: from the skills list, then from role bullets and
    # projects for vocabulary terms named in described work
    by_skill: dict[str, dict] = {}
    unrecognized = []
    for raw in skills_listed:
        canon = normalize.normalize_skill(raw)
        if canon is None:
            unrecognized.append(raw)
            continue
        entry = by_skill.setdefault(canon, {"name": canon, "listed_as": [], "in_described_work": False})
        if raw not in entry["listed_as"]:
            entry["listed_as"].append(raw)

    skill_months: dict[str, list[tuple[int, int]]] = {}
    for _title, span, bullets in role_records:
        text = " ".join(bullets)
        for canon in _skills_named_in(text):
            entry = by_skill.setdefault(canon, {"name": canon, "listed_as": [], "in_described_work": False})
            entry["in_described_work"] = True
            if span:
                skill_months.setdefault(canon, []).append(span)
    for p in resume.get("projects") or []:
        if isinstance(p, dict):
            text = " ".join([_first(p, "name"), _first(p, "description"), " ".join(_bullets(p))])
            for canon in _skills_named_in(text):
                entry = by_skill.setdefault(canon, {"name": canon, "listed_as": [], "in_described_work": False})
                entry["in_described_work"] = True

    normalized_skills = []
    for canon in sorted(by_skill):
        entry = by_skill[canon]
        months = _merged_months(skill_months.get(canon, []))
        if entry["in_described_work"] and entry["listed_as"]:
            basis = "named in described work and listed in skills"
        elif entry["in_described_work"]:
            basis = "named in described work"
        else:
            basis = "listed in skills"
        normalized_skills.append({
            **entry,
            "basis": basis,
            # Years only where the skill is named inside a role with real dates;
            # a listed-only skill gets None rather than a guess.
            "years": round(months / 12, 1) if months else None,
        })

    titles = [t for t, _s2, _b in role_records if t]
    normalized_titles = []
    for t in titles:
        normalized_titles.append({"title": t, "family": normalize.normalize_title(t),
                                  "stated_seniority": normalize.seniority_of_title(t)})

    total_months = _merged_months(spans) if spans else None
    years = round(total_months / 12, 1) if total_months else None
    seniority = _infer_seniority(role_records, normalized_titles, years)

    prefs = {k: v for k, v in (preferences or {}).items() if v not in (None, "", [], {})}

    return {
        "schema": "flockara.candidate_profile",
        "schema_version": PROFILE_SCHEMA_VERSION,
        "profile_version": profile_version(resume, preferences),
        "explicit": {
            "name": _first(contact, "name") if isinstance(contact, dict) else "",
            "location": _s(location),
            "summary": _s(resume.get("summary") or (contact.get("summary") if isinstance(contact, dict) else "")),
            "skills": skills_listed,
            "experience": experience,
            "titles": titles,
            "education": education,
            "certifications": certifications,
        },
        "inferred": {
            "normalized_skills": normalized_skills,
            "unrecognized_skills": unrecognized,
            "normalized_titles": normalized_titles,
            "title_families": sorted({t["family"] for t in normalized_titles if t["family"]}),
            "experience_months": total_months,
            "experience_years": years,
            "experience_basis": (f"merged date ranges of {len(spans)} role(s)"
                                 + (f"; {unparsed} role(s) without parseable dates were not counted" if unparsed else ""))
                                if spans else "no role had parseable start and end dates",
            "seniority": seniority,
        },
        # Only what the caller actually supplied (target roles, locations, work
        # authorization, and so on). Never derived from the resume.
        "preferences": prefs,
    }


def _skills_named_in(text: str) -> set[str]:
    """Vocabulary skills named in free text: single-token variants via the
    token set, multi-word variants via a word-bounded phrase search. Very short
    or ambiguous variants (r, go, ai, ml, cv, dl, tf, py, js, ts) are only
    accepted from a skills list, never from prose, where they collide with
    ordinary words."""
    if not text:
        return set()
    low = " " + text.lower() + " "
    toks = token_set(text)
    found = set()
    for variant, canon in normalize.SKILL_ALIASES.items():
        if variant in _PROSE_AMBIGUOUS:
            continue
        if " " in variant or any(ch in variant for ch in ".+#/-"):
            if re.search(r"(?<![a-z0-9])" + re.escape(variant) + r"(?![a-z0-9])", low):
                found.add(canon)
        elif variant in toks:
            found.add(canon)
    return found


_PROSE_AMBIGUOUS = frozenset({"r", "go", "ai", "ml", "dl", "tf", "py", "js", "ts", "cv (vision)", "rest", "spring",
                              "shell", "node", "express", "swift", "oracle", "dynamo", "containers", "torch",
                              "unix", "elk", "excel", "agile", "scrum", "git"})


def _infer_seniority(role_records, normalized_titles, years) -> dict:
    """Level plus the reason. A level a title states wins (the most recent role
    that states one); total years only fill in when no title says anything."""
    for t in normalized_titles:     # experience is listed most recent first in every shape in use
        if t["stated_seniority"]:
            return {"level": t["stated_seniority"], "basis": f"stated in the title {t['title']!r}", "source": "title"}
    by_years = normalize.seniority_from_years(years)
    if by_years:
        return {"level": by_years, "basis": f"about {years} years of dated experience; no title states a level",
                "source": "years"}
    return {"level": None, "basis": "no title states a level and no dated experience", "source": None}


# --- the text the requirement assessor reads -----------------------------------

def profile_text(resume: dict) -> str:
    """Deterministic plain-text rendering of a structured resume for
    `assessment.rule_assess`. Resume wording is kept verbatim; only layout is
    added. Every line is its own 'sentence' for citation purposes."""
    lines: list[str] = []
    summary = _s(resume.get("summary"))
    if summary:
        lines.append(summary)
    raw = resume.get("skills")
    if isinstance(raw, dict):
        for cat, items in raw.items():
            vals = items if isinstance(items, list) else [items]
            vals = [_s(v) for v in vals if isinstance(v, str) and _s(v)]
            if vals:
                lines.append(f"Skills ({_s(cat)}): " + ", ".join(vals))
    else:
        vals = listed_skills(resume)
        if vals:
            lines.append("Skills: " + ", ".join(vals))
    for r in resume.get("experience") or resume.get("work") or []:
        if not isinstance(r, dict):
            continue
        title, company = _first(r, "title", "position", "role"), _first(r, "company", "name", "organization")
        start, end = _first(r, "start_date", "startDate", "start"), _first(r, "end_date", "endDate", "end")
        head = " at ".join(x for x in (title, company) if x)
        when = " to ".join(x for x in (start, end) if x)
        if head:
            lines.append(head + (f" ({when})" if when else ""))
        lines += _bullets(r)
    for p in resume.get("projects") or []:
        if isinstance(p, dict):
            name = _first(p, "name", "title")
            desc = _first(p, "description", "summary")
            if name or desc:
                lines.append("Project: " + ". ".join(x for x in (name, desc) if x))
            lines += _bullets(p)
    for e in resume.get("education") or []:
        if isinstance(e, dict):
            deg = _first(e, "degree", "studyType")
            field = _first(e, "field_of_study", "area", "field", "major")
            inst = _first(e, "institution", "school", "university")
            parts = " in ".join(x for x in (deg, field) if x)
            line = ", ".join(x for x in (parts, inst) if x)
            if line:
                lines.append("Education: " + line)
    for c in resume.get("certifications") or []:
        if isinstance(c, dict):
            name = _first(c, "name", "title")
            if name:
                issuer = _first(c, "issuer", "authority")
                lines.append("Certification: " + name + (f", {issuer}" if issuer else ""))
        elif _s(c):
            lines.append("Certification: " + _s(c))
    return "\n".join(lines)
