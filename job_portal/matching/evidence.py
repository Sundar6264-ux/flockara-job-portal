"""The candidate evidence index and distinctive evidence matching (fit engine v2).

The evidence index is a compact, versioned, numbered view of a resume: roles
with dates (R), work bullets and project lines (W), skill lists (S), education
(D), certifications (C), the summary (U) and stated preferences (P). Every
claim the engine or a verifier makes about the candidate cites these ids, so
"is this evidence real" is an exact lookup, not a fuzzy quote search, and a
verifier can be sent the index instead of the whole formatted resume.

Distinctive evidence. A requirement is supported only by:
  * a known technical skill or phrase (normalize.SKILL_ALIASES) present in both, or
  * at least two DISTINCTIVE shared words in the same evidence item, or
  * a verified semantic match (added later, by verification, with evidence ids).
A word is distinctive when it is not a stopword or generic filler and it is rare
across real job descriptions (corpus/token_df.json: document frequency from the
live corpus, so "time", "across", "account", "business" are common by data, not
by opinion; rebuild with `python -m job_portal.matching build-token-df`). Known skills are always distinctive however common they are.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from . import families, normalize
from .profile import _skills_named_in, listed_skills, parse_month, _month_index, _merged_months
from .textutil import tokens, normalize_ws, sentences, sha256_text, token_set

EVIDENCE_INDEX_VERSION = "2"
DISTINCT_MAX_RATIO = 0.06      # a word in more than 6% of job descriptions is not distinctive
# Not under a directory named "data": the repository ignores every data/ directory.
_DF_PATH = Path(__file__).resolve().parent / "corpus" / "token_df.json"

# Generic words that pass the length and stopword filters but never prove a
# requirement on their own, whatever the corpus says. Small on purpose: the
# frequency table does most of the work.
GENERIC = frozenset("""
work working team teams support supporting experience experienced business process processes system systems
time account across ability able skills skill strong excellent good great new make use using used
project projects product products customer customers client clients service services solution solutions
management manage managing develop developing development build building design designing
environment environments tools tool technical technology technologies data information role roles
knowledge understanding responsible responsibilities including within other various multiple
""".split())


@lru_cache(maxsize=1)
def _df() -> dict[str, float]:
    try:
        return json.loads(_DF_PATH.read_text())["ratio"]
    except (OSError, ValueError, KeyError):
        # Without the table every uncommon-looking word counts as distinctive and
        # common words start matching again: loud, not silent.
        import logging
        logging.getLogger("job_portal.matching").error("token frequency table missing or unreadable: %s", _DF_PATH)
        return {}


@lru_cache(maxsize=1)
def _skill_tokens() -> frozenset[str]:
    out = set()
    for variant in normalize.SKILL_ALIASES:
        if " " not in variant and len(variant) > 1:
            out.add(variant)
    return frozenset(out)


def singular(token: str) -> str:
    """budgets -> budget, pipelines -> pipeline; leaves class, status, analysis alone."""
    if len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is", "ics")) \
            and token not in _skill_tokens():
        return token[:-3] + "y" if token.endswith("ies") else token[:-1]
    return token


def build_df(conn, out_path: Path = _DF_PATH, min_ratio: float = 0.03) -> dict:
    """Recompute the frequency table from every posting's description (read only on
    the database) and write it. Only words in at least min_ratio of postings are
    kept; a word absent from the table is rarer than that."""
    from collections import Counter
    from datetime import date
    counts: Counter = Counter()
    docs = 0
    for (text,) in conn.execute("SELECT description_text FROM postings WHERE description_text IS NOT NULL"):
        docs += 1
        counts.update(token_set(text))
    ratio = {t: round(n / docs, 4) for t, n in counts.items() if docs and n / docs >= min_ratio}
    data = {"version": "1", "built": date.today().isoformat(), "docs": docs, "min_ratio": min_ratio,
            "ratio": dict(sorted(ratio.items()))}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=0) + "\n")
    _df.cache_clear()
    return {"docs": docs, "tokens": len(ratio), "path": str(out_path)}


def is_distinctive(token: str) -> bool:
    if token in _skill_tokens():
        return True
    if token in GENERIC or len(token) < 3:
        return False
    df = _df()
    if token in df:
        return df[token] < DISTINCT_MAX_RATIO
    one = singular(token)
    if one in GENERIC:
        return False
    return df.get(one, 0.0) < DISTINCT_MAX_RATIO


def is_rare(token: str) -> bool:
    """Absent from the frequency table: under 3% of postings (a product or tool name, usually)."""
    return token not in GENERIC and len(token) >= 3 and singular(token) not in _df() and token not in _df()


def distinctive(text: str) -> frozenset[str]:
    """Distinctive words, singular. Distinctiveness is judged on the singular
    form so a requirement and a resume line always agree on a word."""
    return frozenset(singular(t) for t in token_set(text) if is_distinctive(singular(t)))


def _bigrams(text: str) -> frozenset[tuple[str, str]]:
    """Adjacent word pairs (stop words dropped, singular) with at least one
    distinctive word and no generic word: "paid search", "event streaming"."""
    toks = [singular(t) for t in tokens(text)]
    return frozenset((a, b) for a, b in zip(toks, toks[1:])
                     if a not in GENERIC and b not in GENERIC and (is_distinctive(a) or is_distinctive(b)))


def skills_in(text: str) -> frozenset[str]:
    """Canonical names of known technical skills named in the text, plus
    multi-word variants (via profile._skills_named_in's word-bounded rules)."""
    return frozenset(_skills_named_in(text or ""))


# --- the evidence index ----------------------------------------------------

# "Title at Company (Start to End)". The company itself may carry parentheses
# ("Tata Consultancy Services (embedded at NSE)"), so the dates are the LAST
# parenthetical, and only when it reads as a date range.
_ROLE_LINE = re.compile(r"^(?P<title>[^()]{2,120}?) at (?P<company>.{2,200}?)(?: \((?P<when>[^()]*)\))?$")
_WHEN = re.compile(r"^(?P<start>.+?) to (?P<end>.+)$")
_DATEISH = re.compile(r"\b(?:19|20)\d{2}\b|\bpresent\b|\bcurrent\b", re.I)


def build_index(resume_json: dict | None = None, resume_text: str = "", preferences: dict | None = None) -> dict:
    """The versioned evidence index. From the structured resume when there is one
    (exact roles and dates), else from resume text (roles read from "Title at
    Company (dates)" lines, which is how profile_text renders them)."""
    items: list[dict] = []
    roles: list[dict] = []

    def add(kind, text, role=None):
        text = normalize_ws(text)
        if text:
            items.append({"id": f"{kind}{sum(1 for i in items if i['kind'] == kind) + 1}", "kind": kind, "text": text,
                          **({"role": role} if role else {})})

    if isinstance(resume_json, dict):
        if resume_json.get("summary"):
            add("U", str(resume_json["summary"]))
        for sk in _skill_lines(resume_json):
            add("S", sk)
        for r in resume_json.get("experience") or resume_json.get("work") or []:
            if not isinstance(r, dict):
                continue
            title = str(r.get("title") or r.get("position") or "").strip()
            company = str(r.get("company") or r.get("name") or "").strip()
            start, end = r.get("start_date") or r.get("startDate") or "", r.get("end_date") or r.get("endDate") or ""
            rid = f"R{len(roles) + 1}"
            roles.append(_role(rid, title, company, start, end))
            add("R", f"{title} at {company} ({start} to {end})".replace(" ()", "").replace("( to )", ""), None)
            items[-1]["id"] = rid
            for b in r.get("bullets") or r.get("highlights") or []:
                add("W", str(b), rid)
        for p in resume_json.get("projects") or []:
            if isinstance(p, dict):
                add("W", ". ".join(str(p.get(k) or "") for k in ("name", "description") if p.get(k)))
                for b in p.get("bullets") or []:
                    add("W", str(b))
        for e in resume_json.get("education") or []:
            if isinstance(e, dict):
                deg = " ".join(str(e.get(k) or "") for k in ("degree", "studyType")).strip()
                fld = str(e.get("field_of_study") or e.get("area") or "").strip()
                inst = str(e.get("institution") or e.get("school") or "").strip()
                add("D", f"{deg} in {fld}, {inst}".replace(" in ,", ",").strip(" ,"))
        for c in resume_json.get("certifications") or []:
            name = c.get("name") if isinstance(c, dict) else c
            if name:
                add("C", str(name) + (f", {c.get('issuer')}" if isinstance(c, dict) and c.get("issuer") else ""))
    else:
        current = None
        for s in (line.strip() for line in (resume_text or "").splitlines()):
            if not s:
                continue
            low = s.lower()
            m = _ROLE_LINE.match(s)
            if low.startswith("skills"):
                add("S", s.split(":", 1)[-1])
            elif low.startswith("education:"):
                add("D", s.split(":", 1)[1])
            elif low.startswith("certification:"):
                add("C", s.split(":", 1)[1])
            elif m and len(s) < 260 and ((m.group("when") and _DATEISH.search(m.group("when"))) or len(s) < 90):
                when = _WHEN.match(m.group("when") or "")
                rid = f"R{len(roles) + 1}"
                roles.append(_role(rid, m.group("title"), m.group("company"), when.group("start") if when else "",
                                   when.group("end") if when else ""))
                add("R", s)
                items[-1]["id"] = rid
                current = rid
            elif not items or len(s) > 40 or s.endswith((".", ";")) or s[:1] in "-*\u2022" or len(s.split()) >= 5:
                # short lines are kept unless they look like a name or a heading
                for sent in sentences(s):
                    add("W" if current else "U", sent, current)

    for k, v in sorted((preferences or {}).items()):
        if v not in (None, "", [], {}):
            add("P", f"{k.replace('_', ' ')}: {v}")

    spans = [(r["_a"], r["_b"]) for r in roles if r.get("_a") is not None]
    months = _merged_months(spans) if spans else None
    # Professional experience for seniority: internships and co-ops do not count.
    pro = [(r["_a"], r["_b"]) for r in roles if r.get("_a") is not None
           and not re.search(r"\b(intern|internship|co-?op|student)\b", r["title"], re.I)]
    pro_months = _merged_months(pro) if pro else None
    for r in roles:
        r.pop("_a", None); r.pop("_b", None)
    fams = {families.family_of_title(r["title"]) for r in roles if r["title"]}
    index = {
        "version": EVIDENCE_INDEX_VERSION,
        "items": items,
        "roles": roles,
        "total_months": months,
        "total_years": round(months / 12, 1) if months else None,
        "families": sorted(fams - {"other"}) or (["other"] if fams else []),
        "titles": [r["title"] for r in roles if r["title"]],
        "preferences": {k: v for k, v in (preferences or {}).items() if v not in (None, "", [], {})},
    }
    index["professional_years"] = round(pro_months / 12, 1) if pro_months else None
    index["level"] = families.candidate_level(index["professional_years"], index["titles"][:1])
    index["index_version"] = sha256_text(json.dumps({"v": EVIDENCE_INDEX_VERSION, "items": items,
                                                     "prefs": index["preferences"]}, sort_keys=True))
    return index


def _skill_lines(resume_json: dict) -> list[str]:
    raw = resume_json.get("skills")
    out = []
    if isinstance(raw, dict):
        for cat, vals in raw.items():
            vals = vals if isinstance(vals, list) else [vals]
            vals = [str(v) for v in vals if isinstance(v, str) and v.strip()]
            if vals:
                out.append(f"{cat}: " + ", ".join(vals))
    elif raw:
        out.append(", ".join(listed_skills(resume_json)))
    return out


def _role(rid, title, company, start, end) -> dict:
    s, e = parse_month(start), parse_month(end)
    a = b = None
    if s and e and _month_index(e) >= _month_index(s):
        a, b = _month_index(s), _month_index(e) + 1
    return {"id": rid, "title": normalize_ws(title), "company": normalize_ws(company), "start": normalize_ws(str(start)),
            "end": normalize_ws(str(end)), "months": (b - a) if a is not None else None, "_a": a, "_b": b}


# --- matching ---------------------------------------------------------------

_DESCRIBED = ("W", "R")          # described work and role titles
_CLAIMED = ("S", "U")            # listed skills and the summary: present, depth not shown


def _prepared(index: dict) -> list[tuple[dict, frozenset, frozenset]]:
    key = index.get("index_version") or id(index)
    hit = _PREP_CACHE.get(key)
    if hit is None:
        hit = [(it, distinctive(it["text"]), skills_in(it["text"]), _bigrams(it["text"])) for it in index["items"]
               if it["kind"] != "P"]
        if len(_PREP_CACHE) > 64:
            _PREP_CACHE.clear()
        _PREP_CACHE[key] = hit
    return hit


_PREP_CACHE: dict = {}


def match(index: dict, requirement_text: str, alternatives: list[str] | None = None) -> dict:
    """{"status": supported | listed | weak | not_shown, "evidence": [ids], "basis": str}.
    supported: a known skill, or two distinctive words, in described work.
    partial:   described work shares only one skill with a requirement that names
               three or more other distinctive terms it does not show (Python in
               "analog RF front ends in Python test rigs" is not the ask).
    listed:    the same, but only in a skills list or the summary.
    weak:      a single distinctive word in common: never counted as support."""
    phrases = [requirement_text] + list(alternatives or [])
    best = {"status": "not_shown", "evidence": [], "basis": ""}
    rank = {"not_shown": 0, "weak": 1, "listed": 2, "partial": 2, "supported": 3}
    for phrase in phrases:
        req_skills = skills_in(phrase)
        req_words = distinctive(phrase)
        req_pairs = _bigrams(phrase)
        # an exact technical term: a short phrase (an alternative such as
        # "HubSpot") whose every distinctive word is rare and shown
        exact_term = 0 < len(req_words) <= 2 and all(is_rare(w) for w in req_words)
        hits_strong, hits_listed, weak, thin = [], [], [], []
        skill_words = {w for s in req_skills for w in s.split()}
        for item, words, sk, pairs in _prepared(index):
            shared_skills = req_skills & sk
            shared_words = (req_words & words) - {s for s in shared_skills}
            shared_pairs = req_pairs & pairs
            if shared_skills or len(shared_words) >= 2 or shared_pairs or (exact_term and req_words <= words):
                hit = (item["id"], sorted(shared_skills) or [" ".join(p) for p in sorted(shared_pairs)][:1]
                       or sorted(shared_words)[:3])
                if item["kind"] in _DESCRIBED and len(shared_skills) == 1 and not (shared_words - skill_words) \
                        and not shared_pairs \
                        and len(req_words - skill_words - words) >= 3:
                    thin.append(hit)
                    continue
                (hits_strong if item["kind"] in _DESCRIBED else hits_listed).append(hit)
            elif len(shared_words) == 1:
                weak.append((item["id"], sorted(shared_words)))
        if hits_strong:
            cand = {"status": "supported", "evidence": [h[0] for h in hits_strong[:3]],
                    "basis": "shown in described work: " + ", ".join(hits_strong[0][1])}
        elif thin:
            cand = {"status": "partial", "evidence": [h[0] for h in thin[:2]],
                    "basis": "one named skill shown, the rest of the ask is not: " + ", ".join(thin[0][1])}
        elif hits_listed:
            cand = {"status": "listed", "evidence": [h[0] for h in hits_listed[:2]],
                    "basis": "listed, depth not shown: " + ", ".join(hits_listed[0][1])}
        elif weak:
            cand = {"status": "weak", "evidence": [w[0] for w in weak[:2]], "basis": "one shared word only: " + weak[0][1][0]}
        else:
            cand = {"status": "not_shown", "evidence": [], "basis": ""}
        if rank[cand["status"]] > rank[best["status"]]:
            best = cand
    return best
