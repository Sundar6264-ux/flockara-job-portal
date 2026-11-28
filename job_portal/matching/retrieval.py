"""Local lexical retrieval over the FTS5 index. Its only job is to hand the
assessor a bounded candidate set from the owned corpus - it never scores fit,
and its BM25 rank is not shown to the candidate as a fit number.

Query shape: distinct load-bearing resume terms OR'd together for ranking, and
- if the candidate typed any keywords - those AND'd in front as a hard filter.
Exact technical tokens ('c++', 'rust', 'pmp') go through verbatim because FTS5
matches them literally; that is the whole reason to use a lexical index here
rather than only an embedding.

SQLite's `bm25()` returns a smaller (more negative) number for a better match,
so results are ordered ascending. Column weights favour a title hit over a body
mention, matching the existing dashboard's own relevance intuition without
importing its code.
"""

from __future__ import annotations

import re
import sqlite3

from .textutil import tokens

_MAX_TERMS = 24
_HARD_LIMIT = 200
# BM25 column weights: title, company_name, description_text.
_WEIGHTS = (8.0, 2.0, 1.0)
_FTS_SAFE = re.compile(r'["\n\r]')


def _quote(term: str) -> str:
    return '"' + _FTS_SAFE.sub(" ", term).strip() + '"'


def _distinct(terms: list[str], limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in terms:
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def build_match(resume_text: str, keywords: str = "") -> str:
    resume_terms = _distinct(tokens(resume_text), _MAX_TERMS)
    if not resume_terms:
        raise ValueError("Your resume has too little searchable text to retrieve against.")
    ranked = "(" + " OR ".join(_quote(t) for t in resume_terms) + ")"
    kw_terms = _distinct(tokens(keywords), 8)
    if kw_terms:
        required = " AND ".join(_quote(t) for t in kw_terms)
        return f"{required} AND {ranked}"
    return ranked


def retrieve(conn: sqlite3.Connection, resume_text: str, *, keywords: str = "",
            limit: int = 20) -> list[dict]:
    match = build_match(resume_text, keywords)
    limit = max(1, min(int(limit), _HARD_LIMIT))
    sql = f"""
        SELECT s.posting_id, s.content_hash, s.title, s.company_name, s.locations,
               s.workplace_type, s.employment_type, s.posted_at, s.source_ats,
               s.apply_url, s.canonical_url,
               bm25(fit_posting_fts, {_WEIGHTS[0]}, {_WEIGHTS[1]}, {_WEIGHTS[2]}) AS lexical_rank,
               snippet(fit_posting_fts, 2, '[', ']', ' ... ', 20) AS snippet
        FROM fit_posting_fts
        JOIN fit_posting_snapshot s ON s.posting_id = fit_posting_fts.rowid
        WHERE fit_posting_fts MATCH ?
        ORDER BY lexical_rank
        LIMIT ?
    """
    try:
        rows = conn.execute(sql, (match, limit)).fetchall()
    except sqlite3.OperationalError as exc:
        # A malformed MATCH (odd punctuation in a resume) should read as "no
        # results", not a 500.
        raise ValueError(f"Could not run that retrieval query: {exc}") from exc
    return [dict(r) for r in rows]
