"""Greenhouse Job Board API - public, no auth.

  list   GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
  detail GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{id}
  board  GET https://boards-api.greenhouse.io/v1/boards/{token}

One request returns the whole board. `content` comes back HTML-entity-encoded,
so it needs unescaping. Both `first_published` and `updated_at` are present per
job, so `posted_at` is a real posting date rather than a last-touched date.
"""

from __future__ import annotations

import html
from typing import Iterable

from ..http import HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, as_list, looks_remote

API = "https://boards-api.greenhouse.io/v1/boards"


class GreenhouseConnector:
    ats = "greenhouse"

    def board_url(self, token: str) -> str:
        return f"https://boards.greenhouse.io/{token}"

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        # NotFound / bad JSON -> "not a board". Transient FetchError and
        # CircuitOpen propagate so the caller can tell "gone" from "try later".
        try:
            board = http.get(f"{API}/{token}").json()
            jobs = http.get(f"{API}/{token}/jobs", params={"content": "false"}).json()
        except NotFound:
            return None
        except (ValueError, TypeError):
            return None
        if not isinstance(board, dict) or "name" not in board:
            return None
        meta = jobs.get("meta") if isinstance(jobs, dict) else None
        count = len(as_list(jobs.get("jobs") if isinstance(jobs, dict) else None))
        if isinstance(meta, dict) and meta.get("total") is not None:
            try:
                count = int(meta["total"])
            except (TypeError, ValueError):
                pass
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=board.get("name"),
            job_count=count,
        )

    def list_postings(self, http: HttpClient, token: str, skip_detail=None) -> Iterable[JobPosting]:
        data = http.get(f"{API}/{token}/jobs", params={"content": "true"}).json()
        if not isinstance(data, dict):
            return
        # Greenhouse puts company_name on each job; the token is only a fallback
        # for the rare board that omits it.
        fallback_name = company_from_token(token)
        for job in as_list(data.get("jobs")):
            if isinstance(job, dict):
                yield self._to_posting(token, job, fallback_name)

    def _to_posting(self, token: str, job: dict, fallback_name: str) -> JobPosting:
        raw_html = html.unescape(job.get("content") or "") or None
        location = (job.get("location") or {}).get("name")
        offices = [o.get("name") for o in as_list(job.get("offices")) if o.get("name")]
        departments = [d.get("name") for d in as_list(job.get("departments")) if d.get("name")]
        locations = [location] if location else []
        for off in offices:
            if off not in locations:
                locations.append(off)
        workplace, remote = looks_remote(location, *offices, job.get("title"))
        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=str(job.get("id")),
            title=job.get("title"),
            company_name=job.get("company_name") or fallback_name,
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            department=departments[0] if departments else None,
            team=departments[1] if len(departments) > 1 else None,
            description_html=raw_html,
            description_text=html_to_text(raw_html),
            apply_url=job.get("absolute_url"),
            canonical_url=job.get("absolute_url"),
            posted_at=job.get("first_published") or job.get("updated_at"),
            updated_at=job.get("updated_at"),
            raw=job,
        )


CONNECTOR = GreenhouseConnector()
