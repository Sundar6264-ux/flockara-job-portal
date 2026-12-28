"""Query and ranking over the stored postings.

Two jobs live here:

1. `search()` - turn dashboard filter state into one SQL query. Filters are
   applied in SQL so the result set stays small before anything touches text.

2. `score_against_resume()` - rank those results by how much of each job's own
   vocabulary the resume already covers.

The scorer is deliberately keyword-based, not an LLM call: it is free, instant,
deterministic, and runs over thousands of postings without a network round
trip. It answers "which of these are worth a closer look", which is exactly
what a shortlist needs. The deep, judgement-based scoring is a separate
concern that belongs to whatever tool actually tailors a CV for one job.

Direction matters. The score is the share of *the job's* distinctive terms that
the resume covers - not the share of the resume found in the job, and not
affected by how much else the resume also contains. A three-page CV should
neither out-score nor under-score a focused one covering the same ground -
see _job_coverage()'s own docstring for a real bug this shape avoids.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import sqlite3
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from . import fts, textmatch, workauth
from .equivalents import canonical_text, canonical_token

# Words that carry no signal about fit. Deliberately includes job-ad boilerplate
# ("responsibilities", "candidate", "equal opportunity") - those appear in
# nearly every posting, so leaving them in would score noise.
#
# "roles"/"services"/"building"/"states"/"united"/"engineer"/"engineering"/
# "seeking"/"preferably" added 2026-09-11 after a live QA audit's
# matched-term explanations showed all of these inflating scores on postings
# with nothing real in common with the resume - "engineer"/"engineering" in
# particular because this store skews so heavily toward engineering roles
# that the word is close to universal here, exactly the reasoning "role"/
# "team"/"work" were already stoplisted for.
STOPWORDS = set("""
a about above across after against all also am an and any are as at be because been
before being below between both but by can cannot could did do does doing down during
each few for from further had has have having he her here hers him his how i if in into
is it its itself just me more most my no nor not of off on once only or other our out
over own same she should so some such than that the their them then there these they
this those through to too under until up very was we were what when where which while
who whom why will with would you your yours
ability able across additional applicant applicants application apply background base
benefits candidate candidates career color company competitive culture disability
diverse diversity employee employees employer employment environment equal ethnicity
experience gender great group help identity inclusion inclusive including join
looking love make member national opportunity origin passion people please position
preferred proud qualifications race regard religion require required requirements
responsibilities responsible role roles sex sexual status team teams us use using veteran
work working world year years plus strong excellent good new like well may
services building states united engineer engineers engineering seeking preferably
""".split())

# Short tokens that are real skills and must survive the length filter.
SHORT_SKILLS = {"c", "r", "go", "ml", "ai", "bi", "qa", "ux", "ui", "js", "cd", "ci", "3d"}

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.\-]*")


def tokenize(text: str | None) -> list[str]:
    """Lowercase word tokens, keeping the punctuation that makes a skill name
    ('c++', 'node.js', '.net', 'ci/cd' -> 'ci', 'cd')."""
    if not text:
        return []
    out = []
    for match in _TOKEN_RE.finditer(text.lower()):
        token = match.group(0).strip(".-")
        if not token or token in STOPWORDS:
            continue
        if len(token) < 2 and token not in SHORT_SKILLS:
            continue
        if token.isdigit():
            continue
        out.append(token)
    return out


# --- negation handling for resume text -------------------------------
#
# Real bug (2026-09-11 QA audit): tokenize()/term_counts() have no concept of
# polarity, so a resume line like "No experience in finance" tokenizes "no"
# and "experience" away as stopwords while "finance" survives untouched and
# scores exactly like real finance experience. Reproduced directly: a
# resume stating no sales/nursing/retail/mechanical/recruiting/finance
# experience still ranked an "Area Finance Manager" posting at 84 (matched
# on "finance") and a "Senior Mechanical Engineer" at 40 (matched on
# "mechanical engineering").
#
# Scope is per clause (split on sentence-ending punctuation and newlines) -
# "No Java. Python for 8 years." only negates "Java", the period ends that
# clause. Within a clause, a cue is searched for anywhere (not just at the
# start), so "Backend engineer, not a frontend developer" keeps "backend
# engineer" positive and only drops "frontend developer". Two cue tiers:
#
#   - ENUMERATION cues ("no experience in", "not experienced in", "never
#     worked in", "without experience in") drop everything to the end of
#     the clause, because this is the idiom resumes actually use to list
#     several excluded domains at once ("no experience in sales, nursing,
#     retail, ... or finance") - the whole point is that it has to survive
#     commas and "or".
#   - SINGLE-TARGET cues ("not a/an", "avoid", "exclude", and a bare
#     "no"/"not" with none of the above words following) only drop up to
#     the next comma, so an incidental "not"/"avoid" earlier in a longer
#     clause doesn't swallow real positive evidence that comes after it
#     ("not sure about relocation, but 5 years in backend development"
#     keeps "backend development"; "not a frontend engineer, more
#     comfortable with infra" keeps "infra").
#
# This is intentionally narrow - a full negation-scope parser is a much
# larger NLP problem - and is scoped to the explicit self-declared-exclusion
# phrasing the reported failures actually used, not every way negation can
# appear in English. "never"/"without" only trigger when followed by one of
# the listed words (an ordinary achievement bullet like "Never missed a
# deadline" or "delivered without a single rollback" must not be treated as
# a stated exclusion) - only bare "no"/"not" trigger without a following
# qualifier, matching resumes' own short-form "No Golang." style lists.
#
# Only ever applied to RESUME text. A job description saying "no experience
# required" or "not a remote role" has different semantics this is not
# meant to interpret, and jobs are never run through this.
_CLAUSE_SPLIT_RE = re.compile(r"[.!?;\n]+")
_NEGATION_CUE_RE = re.compile(
    r"\b(?:"
    r"(?P<enum>"
    r"no\s+(?:experience|background|interest)\s*(?:in|with|of)?\s*"
    r"|not\s+(?:experienced|interested)\s*(?:in|with)?\s*"
    r"|never\s+(?:worked|had|used|touched|done)\s*(?:in|with|as)?\s*"
    r"|without\s+(?:experience|background)\s*(?:in|with|of)?\s*"
    r")"
    r"|(?P<single>"
    r"not\s+(?:a|an)\s+"
    r"|avoid(?:ing)?\s+"
    r"|exclud(?:e|ing)\s+"
    r"|no\s+"
    r"|not\s+"
    r")"
    r")",
    re.I,
)


def strip_negated_terms(text: str | None) -> str:
    """Drop the scope of every negation cue from resume text before it is
    tokenized - see the module comment above _NEGATION_CUE_RE for exactly
    what counts as a cue and how far each kind reaches."""
    if not text:
        return ""
    kept = []
    for clause in _CLAUSE_SPLIT_RE.split(text):
        m = _NEGATION_CUE_RE.search(clause)
        if not m:
            kept.append(clause)
            continue
        before = clause[: m.start()]
        if m.group("enum"):
            kept.append(before)
        else:
            after = clause[m.end():]
            comma = after.find(",")
            kept.append(before + (after[comma:] if comma != -1 else ""))
    return " . ".join(kept)


# Real bug (2026-09-11 audit): a bigram used to be counted at FULL weight
# ALONGSIDE both of its full-weight component unigrams, so an adjacent pair
# like "docker kubernetes" contributed three separate positive dimensions
# (docker, kubernetes, "docker kubernetes") to the same TF-IDF vector for
# what is really one piece of evidence - all three then multiply together
# in _job_coverage()'s dot product whenever a job mentions the same pair
# adjacently, inflating its score well beyond what two genuinely unrelated
# shared skills would contribute, and showing as three separate "matched"
# terms in the explanation (see _dedupe_overlapping_terms below for the
# display side of that). Halving the bigram's own weight keeps its real
# purpose - "machine learning" or "product manager" means more than its two
# words apart, so it should still count for something extra - without
# letting one adjacent pair outweigh two unrelated skills mentioned
# elsewhere in the same text. The unigrams themselves are untouched: a
# resume that mentions "docker" and "kubernetes" nowhere near each other
# still gets full credit for both.
_BIGRAM_WEIGHT = 0.5


def term_counts(text: str | None, title: str | None = None, title_weight: int = 3) -> Counter:
    """Term frequencies over unigrams plus adjacent bigrams.

    'machine learning' and 'product manager' mean far more together than apart,
    so bigrams are counted alongside the words they are made of, at a reduced
    weight (_BIGRAM_WEIGHT) so the pair does not simply triple-count the same
    evidence as its two components. Title terms are counted `title_weight`
    times because the title is the strongest statement of what a job actually
    is.
    """
    counts: Counter = Counter()

    def add(chunk: str | None, weight: float) -> None:
        # One spelling per meaning (equivalents.py): "server-side" and "backend",
        # "k8s" and "kubernetes" count as the same term on both sides.
        words = [canonical_token(w) for w in tokenize(canonical_text(chunk) if chunk else chunk)]
        if not words:
            return
        counts.update({w: weight for w in words})
        for a, b in zip(words, words[1:]):
            counts[f"{a} {b}"] += weight * _BIGRAM_WEIGHT

    add(text, 1)
    add(title, title_weight)
    return counts


def terms(text: str | None) -> set[str]:
    """Set form, for callers that only need membership."""
    return set(term_counts(text))


# Title patterns per seniority band. Matched against the title only - a
# description mentioning "reports to the Director" says nothing about the level
# of the role being advertised.
SENIORITY_PATTERNS: dict[str, tuple[str, ...]] = {
    "intern":     ("intern", "internship", "co-op", "coop", "working student"),
    "junior":     ("junior", "jr ", "jr.", "entry level", "entry-level", "graduate", "new grad"),
    "mid":        (),   # handled as "none of the other bands matched"
    "senior":     ("senior", "sr ", "sr.", "snr"),
    "staff":      ("staff",),
    "principal":  ("principal", "distinguished", "fellow"),
    "lead":       ("lead", "leader"),
    "manager":    ("manager", "head of", "engineering manager"),
    "director":   ("director", "vp ", "vp,", "vice president", "chief", "cto", "ceo", "cfo"),
}
_NON_MID = tuple(
    pat for band, pats in SENIORITY_PATTERNS.items() if band != "mid" for pat in pats
)

# julianday() wraps every COALESCE(posted_at, first_seen_at) comparison
# below (this dict, the posted_within_days filter, and the dedup
# ROW_NUMBER() in search()) because posted_at is TEXT written in at least
# three formats by different source ATSes - 'Z'-suffixed UTC, a bare date
# with no time component, and an explicit non-UTC offset like "-04:00" -
# and SQLite compares TEXT lexicographically. Real bug (2026-09-19 audit):
# a posting timestamped "2026-09-17T23:00:00-04:00" is the same instant as
# 2026-09-18T03:00:00Z, genuinely newer than a same-day "...T02:00:00Z"
# posting, but its string starts with "2026-09-17" so raw comparison put it
# dead last under "Newest first" - roughly a fifth of all postings carry a
# format that can be mis-ordered this way. julianday() parses all of SQLite's
# recognized time-value formats (it has handled a trailing UTC offset since
# 3.42.0; this server runs 3.46.1) into one comparable real number, which
# fixes sorting, the "posted within N days" cutoff, and which row a dedup
# group's ROW_NUMBER() treats as newest, all from the one root cause.
SORTS = {
    "relevance": "title_rank DESC, julianday(COALESCE(posted_at, first_seen_at)) DESC",
    "newest":    "julianday(COALESCE(posted_at, first_seen_at)) DESC",
    "oldest":    "julianday(COALESCE(posted_at, first_seen_at)) ASC",
    "salary":    "comp_max DESC NULLS LAST, julianday(COALESCE(posted_at, first_seen_at)) DESC",
    "company":   "company_name COLLATE NOCASE ASC, title COLLATE NOCASE ASC",
}


@dataclass
class Filters:
    query: str = ""
    title_only: bool = False
    exclude: str = ""                                   # words that must NOT appear
    location: list[str] = field(default_factory=list)    # ANY of these (OR)
    country: str = ""
    company: str = ""
    exclude_company: str = ""
    ats: list[str] = field(default_factory=list)
    workplace: list[str] = field(default_factory=list)   # remote|hybrid|onsite|unknown
    seniority: list[str] = field(default_factory=list)
    department: str = ""
    employment_type: str = ""
    posted_within_days: int | None = None
    with_compensation: bool = False
    min_salary: int | None = None
    include_closed: bool = False
    # Work authorization (workauth.py): "" any, "hide", or "only". everify has no hide.
    wa_citizen: str = ""
    wa_clearance: str = ""
    wa_sponsor: str = ""
    wa_everify: str = ""
    # Hide jobs this user already sent to Tailorbird or downloaded, including the
    # same role posted for other locations (matched by dedupe_fingerprint).
    hide_seen_by: str = ""
    # An FTS expression built from the person's resume (resume_match_expr).
    # Retrieval and the filters then run as ONE query, so the country and date
    # filters narrow first and the cap lands on rows that passed them.
    resume_match: str = ""
    # Title keys (lower(trim(title))) that mean nearly what the typed query says
    # (semantic.py). A posting with one of these titles matches the query even
    # without its words; every other filter still applies.
    similar_titles: tuple = ()
    sort: str = "relevance"
    limit: int = 200


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cutoff_iso(days: int) -> str:
    # Rounded down to the hour: "posted within 7 days" does not need second
    # precision, and a cutoff that moved every second made every search a
    # different query to the result cache below. Down, never up, so the window
    # only ever gains the odd posting from its first hour, never loses one.
    return (
        (datetime.now(timezone.utc) - timedelta(days=days))
        .replace(minute=0, second=0, microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


SELECT_COLUMNS = """
    id, source_ats, board_token, external_id, title, company_name, locations,
    remote, workplace_type, team, department, employment_type, compensation,
    comp_min, comp_max, comp_currency,
    apply_url, canonical_url, posted_at, first_seen_at, last_seen_at, status, work_auth
"""
# json_each() has its own `id` column, so search()'s second step names the table.
_POSTING_COLUMNS = ", ".join("postings." + c.strip() for c in SELECT_COLUMNS.split(","))


def _build_clauses(f: Filters, use_fts: bool = False) -> tuple[list[str], list]:
    """Every WHERE clause `f` implies, and the params to go with them - shared
    between search() (which also ranks and paginates) and search_count() (a
    plain COUNT with neither), so the two can never quietly disagree about
    what counts as a match."""
    clauses: list[str] = []
    params: list = []

    if not f.include_closed:
        clauses.append("status = 'open'")

    if f.resume_match:
        clauses.append(_FTS_MATCH)
        params.append(f.resume_match)

    if f.query:
        before = len(clauses)
        # Every group must match - AND rather than OR, so "staff python" doesn't
        # return every Python job in the database. Inside a group (typed with
        # OR) any one term will do. Each term is matched on word boundaries by
        # wordhit(), with LIKE in front of it as the cheap prefilter; see
        # textmatch.py for why substring matching alone was wrong.
        columns = ("title",) if f.title_only else ("title", "company_name", "description_text")
        groups = textmatch.expand(textmatch.parse(f.query))
        if use_fts:
            # The full text index answers the same question in milliseconds
            # (fts.py); the LIKE + wordhit path below is the fallback for a
            # database whose index has not been built.
            expr = textmatch.fts_query(groups, ["title"] if f.title_only else None)
            if expr is None:
                clauses.append("0")  # only punctuation: nothing can match it
            else:
                clauses.append(_FTS_MATCH)
                params.append(expr)
            groups = []
        for group in groups:
            alternatives = []
            for term in group:
                for col in columns:
                    alternatives.append(f"({col} LIKE ? ESCAPE '\\' AND wordhit({col}, ?))")
                    params += [f"%{_escape_like(term.like)}%", term.pattern]
            clauses.append("(" + " OR ".join(alternatives) + ")")
        if f.similar_titles:
            # Keyword match OR a title that means the same thing.
            keyword = " AND ".join(clauses[before:]) or "0"
            del clauses[before:]
            marks = ",".join("?" * len(f.similar_titles))
            clauses.append(f"(({keyword}) OR lower(trim(title)) IN ({marks}))")
            params += list(f.similar_titles)

    if f.location:
        # ANY selected location matches (OR), same as ats/workplace below -
        # picking "Berlin" and "Remote" should widen the results, not
        # require a posting whose text somehow names both.
        ors = []
        for loc in f.location:
            ors.append("locations LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(loc)}%")
        clauses.append("(" + " OR ".join(ors) + ")")

    # Exact match against the inferred `countries` (see geo.py), not a LIKE -
    # this is a <select> of real values on the dashboard, not free text, so
    # there is no typo to be forgiving of. json_each over the JSON array
    # handles a posting that resolved to more than one country the same way
    # location_options() already does for `locations`.
    if f.country:
        clauses.append(
            "EXISTS (SELECT 1 FROM json_each(postings.countries) WHERE value = ?)"
        )
        params.append(f.country)

    if f.company:
        clauses.append("company_name LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(f.company)}%")

    if f.ats:
        clauses.append(f"source_ats IN ({','.join('?' * len(f.ats))})")
        params += f.ats

    if f.workplace:
        # "unknown" is a real, common state - most Greenhouse boards never say.
        # Treat it as an explicitly selectable bucket rather than hiding it.
        picks = [w for w in f.workplace if w != "unknown"]
        parts = []
        if picks:
            parts.append(f"workplace_type IN ({','.join('?' * len(picks))})")
            params += picks
        if "unknown" in f.workplace:
            parts.append("workplace_type IS NULL")
        if parts:
            clauses.append("(" + " OR ".join(parts) + ")")

    if f.exclude:
        # Every excluded word must be absent from title AND description. NOT
        # LIKE is NULL-unsafe in SQL - a posting with no description would drop
        # out of every excluding search - so COALESCE the column first.
        # Word aware too: excluding "intern" must not drop every posting that
        # mentions "internal" or "international".
        excluded = textmatch.terms(f.exclude)
        expr = textmatch.fts_query([excluded], ["title", "description_text"]) if use_fts and excluded else None
        if expr:
            clauses.append("id NOT IN (SELECT rowid FROM postings_fts WHERE postings_fts MATCH ?)")
            params.append(expr)
            excluded = []
        for term in excluded:
            needle = f"%{_escape_like(term.like)}%"
            clauses.append(
                "NOT ((COALESCE(title,'') LIKE ? ESCAPE '\\' AND wordhit(title, ?))"
                " OR (COALESCE(description_text,'') LIKE ? ESCAPE '\\' AND wordhit(description_text, ?)))"
            )
            params += [needle, term.pattern, needle, term.pattern]

    if f.exclude_company:
        for term in f.exclude_company.split(","):
            term = term.strip()
            if term:
                clauses.append("COALESCE(company_name,'') NOT LIKE ? ESCAPE '\\'")
                params.append(f"%{_escape_like(term)}%")

    if f.seniority:
        parts = []
        for band in f.seniority:
            patterns = SENIORITY_PATTERNS.get(band)
            if patterns is None:
                continue
            if band == "mid":
                # "Mid" is not a word titles use; it is what is left once every
                # other band is ruled out.
                sub = " AND ".join(
                    "LOWER(COALESCE(title,'')) NOT LIKE ?" for _ in _NON_MID
                )
                parts.append(f"({sub})")
                params += [f"%{p}%" for p in _NON_MID]
            elif patterns:
                sub = " OR ".join("LOWER(COALESCE(title,'')) LIKE ?" for _ in patterns)
                parts.append(f"({sub})")
                params += [f"%{p}%" for p in patterns]
        if parts:
            clauses.append("(" + " OR ".join(parts) + ")")

    if f.department:
        clauses.append(
            "(COALESCE(department,'') LIKE ? ESCAPE '\\'"
            " OR COALESCE(team,'') LIKE ? ESCAPE '\\')"
        )
        needle = f"%{_escape_like(f.department)}%"
        params += [needle, needle]

    if f.min_salary:
        # comp_max, not comp_min: a $90k-$140k role clears a $120k floor. Only
        # postings whose pay we could actually parse can satisfy this, which is
        # why the UI says so next to the field.
        clauses.append("comp_max IS NOT NULL AND comp_max >= ?")
        params.append(int(f.min_salary))

    if f.employment_type:
        clauses.append("employment_type LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(f.employment_type)}%")

    if f.posted_within_days:
        # julianday() both sides - see SORTS' comment for why a raw string
        # comparison here silently drops postings whose posted_at uses a
        # non-UTC offset near the cutoff.
        clauses.append("julianday(COALESCE(posted_at, first_seen_at)) >= julianday(?)")
        params.append(_cutoff_iso(f.posted_within_days))

    if f.with_compensation:
        clauses.append("compensation IS NOT NULL AND TRIM(compensation) <> ''")

    # Work authorization. NULL (not classified yet) reads as "said nothing", so
    # a hide never drops an unread posting and an only never includes one.
    wa = "COALESCE(work_auth, 0)"
    for choice, bit in ((f.wa_citizen, workauth.CITIZEN), (f.wa_clearance, workauth.CLEARANCE)):
        if choice == "hide":
            clauses.append(f"({wa} & {bit}) = 0")
        elif choice == "only":
            clauses.append(f"({wa} & {bit}) != 0")
    if f.wa_sponsor == "hide":
        # Hide an unqualified "no sponsorship", but keep a posting that also says
        # yes somewhere (a yes with a caveat).
        clauses.append(f"(({wa} & {workauth.NO_SPONSOR}) = 0 OR ({wa} & {workauth.SPONSOR_OK}) != 0)")
    elif f.wa_sponsor == "only":
        clauses.append(f"({wa} & {workauth.SPONSOR_OK}) != 0")
    if f.wa_everify == "only":
        clauses.append(f"({wa} & {workauth.EVERIFY}) != 0")

    if f.hide_seen_by:
        clauses.append(
            "COALESCE(dedupe_fingerprint, 'id-' || id) NOT IN ("
            " SELECT COALESCE(p.dedupe_fingerprint, 'id-' || p.id) FROM postings p WHERE p.id IN ("
            "  SELECT posting_id FROM downloads WHERE user_slug = ?"
            "  UNION SELECT posting_id FROM job_flockara_status WHERE user_slug = ?))"
        )
        params += [f.hide_seen_by, f.hide_seen_by]

    return clauses, params


# Every visit to the dashboard now opens with a search, and most searches repeat
# (the same default filters, the same saved search). Results only change when
# the store is written, so identical queries are answered from memory while the
# database is untouched. The key carries the database and WAL files' modification
# times: any commit (a sync, a purge, a test's insert) changes one of them, so a
# write can never be served stale results. Small and short lived on purpose.
_CACHE: dict[tuple, tuple[float, object]] = {}
_CACHE_TTL = 300.0
_CACHE_MAX = 64


def _db_stamp(conn: sqlite3.Connection) -> tuple:
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return ("memory", id(conn))  # an in-memory database: never shared
    stamp = [path]
    for suffix in ("", "-wal"):
        try:
            st = os.stat(path + suffix)
            stamp += [st.st_mtime_ns, st.st_size]
        except OSError:
            stamp += [0, 0]
    return tuple(stamp)


def _cached(conn: sqlite3.Connection, sql: str, params: list, fetch):
    key = (_db_stamp(conn), sql, tuple(params))
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    value = fetch(conn.execute(sql, params))
    if len(_CACHE) >= _CACHE_MAX:
        for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: _CACHE_MAX // 4]:
            _CACHE.pop(k, None)
    _CACHE[key] = (now, value)
    return value


# How many of the resume's own words go into the retrieval query. Enough to
# describe a career, few enough that FTS stays fast (measured below a tenth of a
# second on the 74K store).
RESUME_QUERY_TERMS = 28


def resume_terms(resume_text: str, limit: int = RESUME_QUERY_TERMS) -> list[str]:
    """The words worth searching for from a resume: its named skills first, then
    its distinctive words (rare across real postings, see matching/evidence.py).
    Imported lazily because job_portal.matching imports this module."""
    from .matching import evidence
    skills = sorted(evidence.skills_in(resume_text))
    words = sorted(evidence.distinctive(resume_text) - {w for s in skills for w in s.split()})
    out: list[str] = []
    for term in skills + words:
        clean = re.sub(r'[^a-z0-9+#./ -]', '', term.lower()).strip()
        if len(clean) > 2 and clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out


def resume_match_expr(conn: sqlite3.Connection, resume_text: str) -> str:
    """An FTS expression matching any of the resume's own terms, or "" when FTS
    is unavailable or the resume yields nothing worth searching.

    Before 2026-09-24 a resume never found anything: retrieval was keyword only,
    the resume just reordered whatever the keywords returned, and with no
    keywords the pool was the newest SCORE_CANDIDATE_CAP postings. A good match
    that did not carry the typed words, or that was a few weeks old, could not
    appear at all. Passed as Filters.resume_match, this runs inside the same
    query as the filters, so the cap lands on postings that actually share
    something with the resume.
    """
    if not fts.available(conn):
        return ""
    terms = resume_terms(resume_text)
    if not terms:
        return ""
    return " OR ".join('"' + t.replace('"', "") + '"' for t in terms)


_FTS_MATCH = "id IN (SELECT rowid FROM postings_fts WHERE postings_fts MATCH ?)"


def _postings_source(conn: sqlite3.Connection, clauses: list[str]) -> str:
    """The FROM target for search() and search_count(). A keyword search finds
    its postings by id from the full text index, and countries and
    dedupe_fingerprint sit after the description and raw JSON in each row, so
    reading the matches from the table walked every description first: 4 to 20
    seconds for a common word with a country filter on a cold cache. The planner
    would not pick idx_postings_lookup on its own with the store's statistics,
    so it is named here, for keyword searches only (2026-10-01). A browse with
    no keywords keeps idx_postings_browse."""
    if _FTS_MATCH in clauses and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_postings_lookup'").fetchone():
        return "postings INDEXED BY idx_postings_lookup"
    return "postings"


def search(conn: sqlite3.Connection, f: Filters, *, limit: int | None = None) -> list[sqlite3.Row]:
    """`limit` overrides f.limit (the dashboard's own "Max results" - what
    gets DISPLAYED) without touching it - score_against_resume() needs a much
    wider candidate pool to search than anyone would want rendered on the
    page at once, see RESUME_SCORE_POOL_LIMIT below for why. Defaults to
    f.limit so ordinary browsing is unaffected."""
    use_fts = fts.available(conn)
    clauses, params = _build_clauses(f, use_fts)

    # Ranking fragment: how many query words hit the *title*. Matching the body
    # alone is nearly worthless for relevance - searching "engineer" otherwise
    # returns a Revenue Analyst whose description happens to mention engineers -
    # so title hits sort to the top even when body matches are allowed. Kept
    # out of _build_clauses(): it only ever affects ORDER BY, never which
    # rows match, so search_count() has no use for it.
    title_rank = "0"
    rank_params: list = []
    groups = textmatch.expand(textmatch.parse(f.query)) if f.query else []
    if groups and use_fts:
        parts = []
        for group in groups:
            expr = textmatch.fts_query([group], ["title"])
            if expr:
                parts.append("(CASE WHEN id IN (SELECT rowid FROM postings_fts WHERE postings_fts MATCH ?) "
                             "THEN 1 ELSE 0 END)")
                rank_params.append(expr)
        title_rank = " + ".join(parts) or "0"
    elif groups:
        parts = []
        for group in groups:
            hit = " OR ".join("(title LIKE ? ESCAPE '\\' AND wordhit(title, ?))" for _ in group)
            parts.append(f"(CASE WHEN {hit} THEN 1 ELSE 0 END)")
            for term in group:
                rank_params += [f"%{_escape_like(term.like)}%", term.pattern]
        title_rank = " + ".join(parts)

    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    # Dedupe location/requisition variants of the same underlying job (see
    # models.JobPosting.dedupe_fingerprint) BEFORE ranking and BEFORE the
    # result limit, not after. Real bug (2026-09-11 QA audit): with no
    # clustering at all, one company's single role occupied 101 rows for
    # different city-specific posting ids, and 115 of the first 200 results
    # under one real filter set were duplicate title+company pairs.
    # ROW_NUMBER() keeps one representative per fingerprint group - the
    # newest, by the same recency signal SORTS already uses elsewhere, with
    # id as a final deterministic tiebreak - and COUNT(*) OVER the same
    # partition is DUPE_COUNT, carried straight through to the caller as an
    # ordinary selected column (dashboard.html reads it to show "+N other
    # locations"). COALESCE falls back to the row's own id (always unique)
    # for the vanishingly-unlikely case of a NULL fingerprint, so a gap
    # there groups with nothing instead of clustering unrelated rows
    # together the way a literal NULL would in a plain PARTITION BY.
    #
    # Two steps since 2026-09-29. Ranking reads only columns that
    # idx_postings_browse carries, so a broad search (no keywords, or just
    # "posted this week") never touches the table itself; the full display
    # columns are then read for the LIMIT winners alone. Done in one step, the
    # store at 300K open postings and 10 GB read every row in full and a plain
    # dashboard visit took about 40 seconds on a cold cache.
    sql = f"""
        WITH ranked AS (
            SELECT id, posted_at, first_seen_at, comp_max, company_name, title,
                   ({title_rank}) AS title_rank,
                   COUNT(*) OVER (PARTITION BY COALESCE(dedupe_fingerprint, 'id-' || id)) AS dupe_count,
                   ROW_NUMBER() OVER (
                       PARTITION BY COALESCE(dedupe_fingerprint, 'id-' || id)
                       ORDER BY julianday(COALESCE(posted_at, first_seen_at)) DESC, id ASC
                   ) AS dupe_rn
            FROM {_postings_source(conn, clauses)}{where_sql}
        )
        SELECT id, title_rank, dupe_count, dupe_rn FROM ranked WHERE dupe_rn = 1
        ORDER BY {SORTS.get(f.sort, SORTS["relevance"])}
        LIMIT ?
    """
    ordered_params = rank_params + params
    effective_limit = f.limit if limit is None else limit
    ordered_params.append(max(1, min(effective_limit, 20000)))

    def fetch(cur):
        top = [[r["id"], r["title_rank"], r["dupe_count"], r["dupe_rn"]] for r in cur.fetchall()]
        if not top:
            return []
        # Same columns, same order as the ranked query returned them.
        return conn.execute(
            f"""
            SELECT {_POSTING_COLUMNS},
                   json_extract(j.value, '$[1]') AS title_rank,
                   json_extract(j.value, '$[2]') AS dupe_count,
                   json_extract(j.value, '$[3]') AS dupe_rn
            FROM json_each(?) j JOIN postings ON postings.id = json_extract(j.value, '$[0]')
            ORDER BY j.key
            """,
            [json.dumps(top)],
        ).fetchall()

    return _cached(conn, sql, ordered_params, fetch)


def search_count(conn: sqlite3.Connection, f: Filters) -> int:
    """The true number of DEDUPED postings matching `f`, ignoring f.limit -
    what search() actually returns can be capped well below this. Lets the
    dashboard say "Found 3,459 jobs" even when only 200 are rendered,
    instead of the misleading "200 matches" a naive len(rows) would give
    once the result set is bigger than the page size. Counts distinct
    dedupe_fingerprint groups, not raw rows, for the same reason search()
    dedupes before its own LIMIT - otherwise this number would count 101
    location variants of one role as 101 separate jobs."""
    clauses, params = _build_clauses(f, fts.available(conn))
    sql = "SELECT COUNT(DISTINCT COALESCE(dedupe_fingerprint, 'id-' || id)) AS c FROM " + _postings_source(conn, clauses)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return _cached(conn, sql, params, lambda cur: cur.fetchone()["c"])


# Scoring reads every candidate's full description; cap the work per request.
# Used for two things that must match: how many rows _render_results() asks
# search() for when a resume is attached (via the `limit=` override), and how
# many of those score_against_resume() actually scores (raising one without
# the other either wastes the wider fetch or silently re-truncates it).
#
# 8,000 was picked from a real timing run against this store (~0.45ms/posting
# for the description-reading + tokenizing step): ~600 was near-instant but
# scored under 1% of a ~72K-posting corpus whenever a search had no keywords
# to narrow it - a broad resume search without keywords is a completely
# reasonable thing to do, and with no query, "relevance" sort degrades to
# newest-first (see SORTS above), so those ~600 were always the same 600
# newest postings, never the ones a 13-page, wide-ranging resume would
# actually fit best. 8,000 runs in ~2s here and covers over 10% of the store
# per search - a real improvement without becoming a multi-second wait.
# Scoring literally everything (~72K) measured at ~34s in the same test,
# too slow for one interactive request.
SCORE_CANDIDATE_CAP = 8000
RESUME_SCORE_POOL_LIMIT = SCORE_CANDIDATE_CAP
# Terms seen in only one posting are typos, names and one-off phrasings. They
# add nothing but noise to a similarity measure, so they leave the vocabulary.
MIN_DOC_FREQUENCY = 2

# Real bug (found 2026-09-17, live user report): a posting with almost no
# description text (a failed detail-fetch stored as the literal string
# "UNAVAILABLE", or a genuinely near-empty one) has a tiny job vector, and
# _job_coverage() normalizes only by the JOB's own vector norm - so even one
# coincidental word overlap with the resume produces a similarity that,
# divided by that tiny denominator, comes out disproportionately high.
# Confirmed directly: a "Field Intern" posting whose entire description was
# "UNAVAILABLE" scored 100 (the best match in its set) at raw similarity
# 0.350 - higher than a genuinely strong, well-described Senior Backend
# Engineer match at 0.262. Because every score is shown RELATIVE to the
# best match in the set, that one outlier compressed every other posting's
# displayed score, and in one real user's filtered search, silently kept
# 13 genuinely good matches (which should have read 73-100) below their
# stated 70+ threshold, leaving only 5 visible instead of 18. A posting
# this short carries no real signal either way - positive or negative -
# so it is excluded from scoring entirely (never gets a job_vec, so it can
# never become `best` and can never display a fake score) rather than
# guessed at, the same "insufficient evidence, don't invent a verdict"
# principle app/matching/assessment.py already applies per-requirement.
MIN_DESCRIPTION_CHARS_FOR_SCORING = 50

# A second, independent "insufficient evidence" check, on how the match
# itself is composed rather than on the job's raw text. Real bug (2026-09-19
# audit, live user report of a discrepancy between this scorer and a
# separate LLM-based one): MIN_DESCRIPTION_CHARS_FOR_SCORING only catches
# near-empty placeholder text - a posting can clear 50 characters by a wide
# margin and still let one or two coincidental word matches carry the whole
# score. Confirmed directly against a real backend/ML resume: a real
# 377-character "Delivery Driver" posting scored 70/100 "strong" - a
# top-15 result ahead of several genuine DevOps/AI matches - entirely on
# generic English words ("driver"/"table"/"orders") that mean something
# else in tech vocabulary, and a real 193-character non-English posting
# whose only tokenizable content was "Additional Information" scored a
# perfect 100, the single best match in its whole result set, from sharing
# just the word "information".
#
# A first attempt gated on job_norm_sq (the job's total TF-IDF-weighted
# vocabulary mass) below an absolute floor calibrated against a large
# sample of this corpus. That broke on any genuinely narrow search: idf
# itself is computed over whatever candidate pool is actually being scored
# (see score_against_resume()), so a small pool - a specific keyword
# search can easily return under a dozen candidates - mechanically shrinks
# every job_norm_sq in it, real postings included. Confirmed directly: a
# 5-result real search for "rust distributed database raft consensus"
# scored "Senior Distributed Systems Engineer" (norm_sq 942) as 0 under
# that fix, when it was a real 46/100 "fair" match before it and should
# have stayed one.
#
# What actually separates the two confirmed false positives from every
# genuine match checked (including in that same 5-result pool) is not
# vocabulary size but SHARED-TERM CONCENTRATION: what fraction of the
# total matched weight comes from the single heaviest shared term. A
# coincidental match rides on one or two words - the "information" case is
# literally 100% one term, "Delivery Driver" is 31% on "driver" alone.
# A genuine match spreads across dozens-to-hundreds of shared terms, none
# dominant, whether the pool is 5 postings or 4,000: every legitimate
# match sampled (large and small pools alike) measured under 10%
# top-term share with 50+ shared terms, while every confirmed false
# positive measured 24% or higher with 10 or fewer. This ratio needs no
# knowledge of the candidate pool's size or the corpus's overall scale -
# it is intrinsic to the one resume/job pair - which is exactly why it
# survives the narrow-search case the first attempt did not.
MAX_SINGLE_TERM_MATCH_SHARE = 0.2

# Bands are RELATIVE to the current result set, not absolute. Measured against
# this corpus with _job_coverage() (re-measured 2026-09-07 after fixing the
# formula below - the old symmetric-cosine numbers this comment used to cite
# are no longer the right scale), a real resume used as its own "job
# description" (the best case possible - full overlap) scores about 0.49; a
# genuinely good but ordinary resume/job pair scores roughly 0.03-0.05; pure
# random noise scores about 0.01-0.013. An absolute "0.22 = strong" threshold
# would still be meaningless across resumes (the ceiling moves with how rare
# the resume's vocabulary is), so the label describes standing within the
# results actually returned.
STRONG_BAND = 70      # of the best match in this result set
FAIR_BAND = 40

# If even the top match is below this raw similarity, the whole result set is a
# poor fit and the page should say so rather than dressing it up as a 100.
# 0.02 sits between the ~0.01-0.013 noise floor and the ~0.03+ floor of a
# genuinely reasonable match, both measured directly against this corpus (see
# the comment above) - not the same threshold value as before the formula fix,
# since job coverage's natural scale is roughly half to a fifth of the old
# symmetric cosine's.
LOW_CONFIDENCE_SIMILARITY = 0.02


@dataclass
class Scored:
    row: sqlite3.Row
    score: int          # 0-100, relative to the best match in this result set
    similarity: float   # raw job-coverage score, kept so the page can flag a weak result set
    band: str           # strong | fair | weak - also relative to this result set
    matched: list[str]  # shared terms that contributed most
    missing: list[str]  # the job's heaviest terms the resume does not have


def _dedupe_overlapping_terms(sorted_items: list[tuple[str, float]], limit: int) -> list[str]:
    """Pick the top `limit` terms by weight, but never show a bigram
    alongside a unigram it's made of. Real bug (2026-09-11 audit): the
    "matched" explanation could list "docker kubernetes", "docker" AND
    "kubernetes" as three separate pieces of evidence, when a reader sees
    that as one adjacent mention counted three times. Whichever form (the
    bigram, or its components) sorts higher claims those words; anything
    else that would reuse an already-claimed word is skipped, regardless of
    whether the bigram or the unigrams came first in sorted order."""
    chosen: list[str] = []
    claimed: set[str] = set()
    for term, _ in sorted_items:
        words = term.split()
        if any(w in claimed for w in words):
            continue
        chosen.append(term)
        claimed.update(words)
        if len(chosen) >= limit:
            break
    return chosen


def _tfidf(counts: Counter, idf: dict[str, float]) -> dict[str, float]:
    """Log-scaled term frequency times inverse document frequency. Log scaling
    stops a description that repeats "engineer" nine times from swamping
    everything else."""
    return {
        term: (1 + math.log(n)) * idf[term]
        for term, n in counts.items()
        if term in idf
    }


def _job_coverage(resume_vec: dict[str, float], job_vec: dict[str, float]) -> tuple[float, dict[str, float]]:
    """How much of THIS JOB's own weighted vocabulary the resume covers -
    normalized by the job's vector alone, not the resume's too.

    This used to be plain symmetric cosine (dot / (norm(resume) * norm(job))),
    which is the textbook formula but the wrong shape for this: dividing by
    the RESUME's own norm means a long, wide-ranging resume scores lower
    against the exact same job than a short one that happens to contain only
    the relevant terms, purely because the long resume's vector is bigger -
    confirmed directly (2026-09-07): the identical relevant content, with a
    pile of unrelated content appended to simulate a long multi-domain
    resume, more than halved the score (0.40 -> 0.19 in one isolated test)
    despite covering the job exactly as well. That is the opposite of what
    both this module's own docstring ("a rambling three-page CV gets no
    advantage over a focused one" - said nothing about a *disadvantage*,
    which is what actually existed) and this function's own name promised.
    Normalizing by the job's norm alone fixes it: coverage of the job's
    vocabulary is unaffected by whatever else the resume also contains, so
    a 13-page resume that truly covers a job's needs scores the same as a
    1-page resume covering the identical needs - see docs/DEVELOPMENT.md's "Fit
    scoring" section for the numbers from that test.
    """
    if not resume_vec or not job_vec:
        return 0.0, {}
    # Iterate the smaller vector; a resume is far smaller than a job corpus term set.
    small, large = (resume_vec, job_vec) if len(resume_vec) <= len(job_vec) else (job_vec, resume_vec)
    shared = {t: small[t] * large[t] for t in small if t in large}
    dot = sum(shared.values())
    if dot <= 0:
        return 0.0, {}
    if max(shared.values()) / dot > MAX_SINGLE_TERM_MATCH_SHARE:
        # Insufficient evidence, same principle as MIN_DESCRIPTION_CHARS_FOR_
        # SCORING above but catching what a character count can't: almost
        # the entire match rides on one coincidental shared word rather than
        # broad-based overlap - see MAX_SINGLE_TERM_MATCH_SHARE's comment.
        return 0.0, {}
    job_norm_sq = sum(v * v for v in job_vec.values())
    return (dot / job_norm_sq if job_norm_sq else 0.0), shared


_DATE_SORT_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _sort_date_key(row: sqlite3.Row) -> datetime:
    """Matches SORTS' own COALESCE(posted_at, first_seen_at), parsed into a
    real UTC datetime rather than compared as a raw string.

    Real bug (2026-09-19 audit): different source ATSes write posted_at in
    at least three formats - 'Z'-suffixed UTC (most rows), a bare date with
    no time component, and an explicit non-UTC offset like "-04:00" - and
    raw string comparison does not track real chronological order across
    them. A non-UTC offset near a day boundary is the clearest case: a
    posting timestamped "2026-09-17T23:00:00-04:00" is the same instant as
    2026-09-18T03:00:00Z - genuinely newer than a same-day "...T02:00:00Z"
    posting - but its string starts with "2026-09-17", so raw comparison
    ranked it as the OLDEST of the two, the opposite of correct. Parsing
    into an actual UTC-normalized datetime and comparing those fixes every
    format mismatch at once instead of special-casing each one.

    A missing or unparseable value sorts as the earliest possible instant,
    same as the old empty-string sentinel did for ascending order.
    """
    value = row["posted_at"] or row["first_seen_at"]
    if not value:
        return _DATE_SORT_MIN
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return _DATE_SORT_MIN
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resort_scored(scored: list[Scored], sort: str) -> None:
    """Order `scored` in place the way `sort` promises, with fit similarity
    as the tie-break for every mode except "relevance" itself (where fit
    descending IS the promised order).

    Real bug (2026-09-11 audit): the caller's chosen sort was silently
    discarded whenever a resume was loaded - this function did not exist,
    and score_against_resume() always finished with a flat similarity sort
    no matter what was asked for. "Newest first" showed ages like 3d, 12d,
    16d, ...; "Highest pay" put a $220K result above $304K/$370K/$445K
    ones - both in fit order, never the order the dropdown actually
    promised. `scored`'s incoming order is already correct for the *pool*
    (search() applied this same SORTS mapping when fetching it), but
    finishing with a plain similarity sort threw that away regardless of
    what had been requested.
    """
    if sort == "oldest":
        scored.sort(key=lambda s: (_sort_date_key(s.row), -s.similarity))
    elif sort == "newest":
        scored.sort(key=lambda s: (_sort_date_key(s.row), s.similarity), reverse=True)
    elif sort == "salary":
        scored.sort(key=lambda s: (
            s.row["comp_max"] is None, -(s.row["comp_max"] or 0), -s.similarity,
        ))
    elif sort == "company":
        scored.sort(key=lambda s: (
            (s.row["company_name"] or "").lower(), (s.row["title"] or "").lower(), -s.similarity,
        ))
    else:  # "relevance", and any unrecognized value - matches SORTS' own default
        scored.sort(key=lambda s: s.similarity, reverse=True)


def score_against_resume(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], resume_text: str, sort: str = "relevance",
) -> list[Scored]:
    """Rank rows by TF-IDF term coverage between the resume and each job.

    _job_coverage() measures overlap on the terms that distinguish these
    postings from one another, normalized against the JOB's own vocabulary
    only - so it is resume-length-neutral: a rambling 13-page CV gets
    neither an advantage nor a disadvantage against a focused one that
    covers the same ground.

    The displayed score is *relative* - 100 is the best match in this result set,
    not a claim of 100% suitability. The absolute band is carried separately so
    the page can say plainly when even the best match is weak.

    `sort` is the dashboard's own selected order (see SORTS) - honored via
    _resort_scored() below rather than always finishing in fit order.
    """
    if not rows:
        return []
    resume_counts = term_counts(strip_negated_terms(resume_text))
    if not resume_counts:
        return [Scored(r, 0, 0.0, "weak", [], []) for r in rows]

    candidates = rows[:SCORE_CANDIDATE_CAP]
    ids = [r["id"] for r in candidates]
    job_counts: dict[int, Counter] = {}
    for chunk_start in range(0, len(ids), 500):
        chunk = ids[chunk_start:chunk_start + 500]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT id, title, description_text FROM postings WHERE id IN ({marks})", chunk
        ):
            if len(row["description_text"] or "") < MIN_DESCRIPTION_CHARS_FOR_SCORING:
                continue  # insufficient evidence - see MIN_DESCRIPTION_CHARS_FOR_SCORING
            job_counts[row["id"]] = term_counts(row["description_text"], row["title"])

    df: Counter = Counter()
    for counts in job_counts.values():
        df.update(counts.keys())
    n_docs = max(1, len(job_counts))
    idf = {
        term: math.log(1 + n_docs / count)
        for term, count in df.items()
        if count >= MIN_DOC_FREQUENCY
    }

    resume_vec = _tfidf(resume_counts, idf)

    scored: list[Scored] = []
    for row in candidates:
        counts = job_counts.get(row["id"])
        if not counts:
            scored.append(Scored(row, 0, 0.0, "weak", [], []))
            continue
        job_vec = _tfidf(counts, idf)
        similarity, shared = _job_coverage(resume_vec, job_vec)
        matched = _dedupe_overlapping_terms(
            sorted(shared.items(), key=lambda kv: kv[1], reverse=True), 10
        )
        missing = _dedupe_overlapping_terms(
            sorted(
                ((t, w) for t, w in job_vec.items() if t not in shared),
                key=lambda kv: kv[1], reverse=True,
            ),
            10,
        )
        scored.append(Scored(row, 0, similarity, "weak", matched, missing))

    best = max((s.similarity for s in scored), default=0.0)
    for item in scored:
        item.score = int(round(100 * item.similarity / best)) if best > 0 else 0
        item.band = (
            "strong" if item.score >= STRONG_BAND
            else "fair" if item.score >= FAIR_BAND
            else "weak"
        )

    _resort_scored(scored, sort)
    scored.extend(Scored(r, 0, 0.0, "weak", [], []) for r in rows[SCORE_CANDIDATE_CAP:])
    return scored


def facet_counts(conn: sqlite3.Connection) -> dict:
    """Summary numbers for the dashboard header and filter hints.

    Built on the same deduped representative-row set search() itself uses
    (one row per dedupe_fingerprint group, the newest of the group wins the
    same way search()'s own ranked/dupe_rn CTE picks it), not a raw
    COUNT(*) over postings. Real bug (2026-09-19 audit): a role cross-posted
    to N city/office listings is N rows sharing one dedupe_fingerprint, and
    every facet here counted raw rows - the dashboard's "N open jobs"
    header alone read 12% too high (75,202 raw vs 67,106 actual distinct
    jobs on a real measurement), and with_salary/by_ats/by_workplace
    inherited the same inflation since they group the same un-deduped rows.
    "companies" was already correct (COUNT(DISTINCT company_name) already
    collapses a company's own location variants), kept as-is here since the
    deduped set contains the exact same company names as the raw one.
    """
    rows = conn.execute(
        """
        SELECT source_ats, comp_max, workplace_type, company_name FROM (
            SELECT source_ats, comp_max, workplace_type, company_name,
                   ROW_NUMBER() OVER (
                       PARTITION BY COALESCE(dedupe_fingerprint, 'id-' || id)
                       ORDER BY julianday(COALESCE(posted_at, first_seen_at)) DESC, id ASC
                   ) AS dupe_rn
            FROM postings WHERE status = 'open'
        ) WHERE dupe_rn = 1
        """
    ).fetchall()

    by_ats = Counter(r["source_ats"] for r in rows)
    by_workplace = Counter((r["workplace_type"] or "unknown") for r in rows)
    return {
        "open": len(rows),
        "companies": len({r["company_name"] for r in rows}),
        "by_ats": dict(by_ats.most_common()),
        "with_salary": sum(1 for r in rows if r["comp_max"] is not None),
        "by_workplace": dict(by_workplace.most_common()),
    }


# Datalist size for the dashboard's Location field - big enough to cover
# every place actually worth typing, small enough that the browser's
# native autocomplete stays fast and the page stays a reasonable size.
LOCATION_OPTIONS_LIMIT = 400


def location_options(conn: sqlite3.Connection, limit: int = LOCATION_OPTIONS_LIMIT) -> list[str]:
    """The most common individual `locations` entries across open postings,
    for the dashboard's Location <datalist> - typing "Berlin" and getting a
    dropdown suggestion beats typing "Berlni" and silently getting zero
    results. `locations` is a JSON array (each posting can list several,
    e.g. ["San Francisco, California", "New York, New York"]) so json_each
    flattens it before counting - a plain LIKE '%...%' over the raw JSON
    text would suggest whole arrays, not the individual places inside them.

    Deliberately not filtered to just the US: this datalist replaces both
    the old Location AND Country boxes (see dashboard.html), and a good
    chunk of the store is non-US roles ("Berlin, Germany", "Toronto, ON,
    Canada") that a US-only list would make just as hard to find as the
    typo problem this exists to solve. Sorted by how often each value
    actually appears, most common first, since that is what a person
    scanning a long autocomplete list benefits from - alphabetical order
    is what the browser's own filter-as-you-type already gives for free
    once they've typed a letter or two.
    """
    rows = conn.execute(
        """
        SELECT je.value AS loc, COUNT(*) AS c
        FROM postings, json_each(postings.locations) je
        WHERE postings.status = 'open' AND trim(je.value) != ''
        GROUP BY je.value
        ORDER BY c DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [r["loc"] for r in rows]


def country_options(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """(country, open posting count) for every country geo.infer_countries()
    recognized, alphabetical - the clean dropdown a single company's own
    careers page gets almost for free (it only ever has its own handful of
    offices to dedupe) is exactly what an inferred, structured field makes
    possible here too, instead of the free-text guesswork `locations` alone
    allows for.

    Counts only each dedupe_fingerprint group's representative row's own
    `countries` (same representative facet_counts() uses), not every raw
    row - a role cross-posted to many same-country cities used to count
    once per city instead of once per actual job. Real bug (2026-09-19
    audit): one country's count was off by over a thousand on a real
    measurement, purely from repeat-city duplication of a handful of
    heavily cross-posted roles.
    """
    rows = conn.execute(
        """
        SELECT je.value AS country, COUNT(*) AS c
        FROM (
            SELECT countries FROM (
                SELECT countries,
                       ROW_NUMBER() OVER (
                           PARTITION BY COALESCE(dedupe_fingerprint, 'id-' || id)
                           ORDER BY julianday(COALESCE(posted_at, first_seen_at)) DESC, id ASC
                       ) AS dupe_rn
                FROM postings WHERE status = 'open'
            ) WHERE dupe_rn = 1
        ) rep, json_each(rep.countries) je
        GROUP BY je.value
        ORDER BY je.value ASC
        """
    ).fetchall()
    return [(r["country"], r["c"]) for r in rows]


def similar_only(conn: sqlite3.Connection, keyword_filters: Filters, ids: list[int], similar: set[str]) -> set[int]:
    """Which of these results are here only because of a similar title (so the
    page can say so): their title is in `similar` and the keywords alone would
    not have matched them."""
    if not ids or not similar:
        return set()
    marks = ",".join("?" * len(ids))
    candidates = {r[0] for r in conn.execute(
        f"SELECT id FROM postings WHERE id IN ({marks}) AND lower(trim(title)) IN ({','.join('?' * len(similar))})",
        list(ids) + sorted(similar))}
    if not candidates:
        return set()
    clauses, params = _build_clauses(replace(keyword_filters, include_closed=True), fts.available(conn))
    marks = ",".join("?" * len(candidates))
    where = " AND ".join(clauses + [f"id IN ({marks})"])
    matched = {r[0] for r in conn.execute(f"SELECT id FROM postings WHERE {where}", params + sorted(candidates))}
    return candidates - matched


def cap_similar(items: list, similar_only: set[int], *, key, share: float = 0.25, minimum: int = 10) -> list:
    """Expansion never floods a page: at most `share` of what is shown (at least
    `minimum`) comes only from a similar title, keeping the best ranked ones."""
    cap = max(minimum, int(len(items) * share))
    kept, extra = [], 0
    for item in items:
        if key(item) in similar_only:
            extra += 1
            if extra > cap:
                continue
        kept.append(item)
    return kept
