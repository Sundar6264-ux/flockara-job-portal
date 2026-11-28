"""Fit aware ranking signals applied on top of keyword relevance (search.py).

Keyword overlap alone let a Product Manager, a Procurement Manager and a
Product Designer into a backend engineer's top 20, because their postings
share plenty of words with an engineering resume. These signals are cheap
(title and a stored bitmask only, no requirement parsing) and multiply the
relevance score, so an unrelated role sinks but stays in the list: nothing is
hidden, and the reason is visible on the row for debugging.

  family       job family vs the families the candidate's roles show (families.py)
  seniority    levels the job sits above the candidate's dated experience
  work_auth    the posting's stated restrictions vs the candidate's sponsorship need
  remote       an on site posting vs a candidate who stated remote only
"""

from __future__ import annotations

from .. import workauth
from . import engine_v2, families

FAMILY_FACTOR = {1.0: 1.0, 0.8: 0.9, 0.5: 0.7, 0.4: 0.45, 0.0: 0.15}


def factors(row, index: dict) -> dict:
    title = row["title"] or ""
    fam = families.compatibility(families.family_of_title(title), set(index.get("families") or []))
    gap = families.seniority_gap(title, index.get("professional_years"), index.get("titles") or [])
    sen = 1.0 if gap <= 1 else 0.8 if gap == 2 else 0.5
    prefs = {k.lower(): str(v).lower() for k, v in (index.get("preferences") or {}).items()}
    auth = 1.0
    bits = row["work_auth"] if "work_auth" in row.keys() else 0
    if prefs.get("sponsorship_required") in ("true", "yes", "1") and bits and (
            bits & (workauth.NO_SPONSOR | workauth.CITIZEN | workauth.CLEARANCE)) and not bits & workauth.SPONSOR_OK:
        auth = 0.4
    remote = 1.0
    if "only" in prefs.get("remote_preference", "") and "remote" in prefs.get("remote_preference", "") \
            and (row["workplace_type"] if "workplace_type" in row.keys() else None) == "onsite":
        remote = 0.6
    return {"family": FAMILY_FACTOR.get(fam, 0.5), "seniority": sen, "work_auth": auth, "remote": remote}


def rerank(items: list, resume_text: str, preferences: dict | None = None, *, window: int = 200) -> list:
    """Reorder the first `window` scored items by relevance x fit factors, and
    rescale their 0 to 100 score against the new best. Items past the window
    keep their order behind them. Each re-ranked item gets .fit_factors."""
    if not items or not resume_text:
        return items
    index = engine_v2.index_for(resume_text, preferences)
    head, tail = items[:window], items[window:]
    for it in head:
        f = factors(it.row, index)
        it.fit_factors = f
        it.raw_similarity = it.similarity
        it.similarity = it.similarity * f["family"] * f["seniority"] * f["work_auth"] * f["remote"]
    head.sort(key=lambda it: it.similarity, reverse=True)
    best = max((it.similarity for it in head), default=0.0)
    from ..search import FAIR_BAND, STRONG_BAND
    for it in head:
        it.score = int(round(100 * it.similarity / best)) if best > 0 else 0
        it.band = "strong" if it.score >= STRONG_BAND else "fair" if it.score >= FAIR_BAND else "weak"
    return head + tail
