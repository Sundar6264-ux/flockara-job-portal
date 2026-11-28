"""Ashby public Posting API - no auth.

  list  GET https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true

One request returns the board. No incremental handle, so sync diffs against the
stored content hash.

Two payload traps this connector handles: `isRemote` is true for *hybrid* roles
as well as remote ones (so `workplaceType` is the field to trust), and the
compensation summary lives under the nested `compensation` object, not at the
top level of the job.
"""

from __future__ import annotations

from typing import Iterable

from ..http import HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, as_list, normalize_workplace, remote_from_workplace

API = "https://api.ashbyhq.com/posting-api/job-board"


class AshbyConnector:
    ats = "ashby"

    def board_url(self, token: str) -> str:
        return f"https://jobs.ashbyhq.com/{token}"

    def _fetch(self, http: HttpClient, token: str):
        return http.get(f"{API}/{token}", params={"includeCompensation": "true"}).json()

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        try:
            data = self._fetch(http, token)
        except NotFound:
            return None
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or "jobs" not in data:
            return None
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=data.get("name") or company_from_token(token),
            job_count=len(as_list(data.get("jobs"))),
        )

    def list_postings(self, http: HttpClient, token: str, skip_detail=None) -> Iterable[JobPosting]:
        data = self._fetch(http, token)
        if not isinstance(data, dict):
            return
        board_name = data.get("name") or company_from_token(token)
        for job in as_list(data.get("jobs")):
            # isListed=false means Ashby is not showing it on the public board.
            if isinstance(job, dict) and job.get("isListed") is not False:
                yield self._to_posting(token, job, board_name)

    def _to_posting(self, token: str, job: dict, board_name: str | None) -> JobPosting:
        html_body = job.get("descriptionHtml") or None
        secondary = [
            s.get("location") for s in as_list(job.get("secondaryLocations")) if s.get("location")
        ]
        locations = [loc for loc in [job.get("location"), *secondary] if loc]

        workplace = normalize_workplace(job.get("workplaceType"))
        remote = remote_from_workplace(workplace)
        if workplace is None and job.get("isRemote") is not None:
            # No workplaceType. isRemote covers remote-or-hybrid, so it can only
            # ever prove "not remote"; a true value stays unknown.
            remote = False if not job["isRemote"] else None

        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=str(job.get("id")),
            title=job.get("title"),
            company_name=board_name,
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            team=job.get("team"),
            department=job.get("department"),
            employment_type=job.get("employmentType"),
            description_html=html_body,
            description_text=job.get("descriptionPlain") or html_to_text(html_body),
            compensation=_compensation(job),
            apply_url=job.get("applyUrl"),
            canonical_url=job.get("jobUrl") or job.get("applyUrl"),
            posted_at=job.get("publishedAt"),
            updated_at=job.get("updatedAt") or job.get("publishedAt"),
            raw=job,
        )


def _compensation(job: dict) -> str | None:
    comp = job.get("compensation")
    if not isinstance(comp, dict):
        return None
    for key in ("compensationTierSummary", "scrapeableCompensationSalarySummary"):
        value = comp.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for tier in as_list(comp.get("compensationTiers")):
        summary = tier.get("tierSummary") if isinstance(tier, dict) else None
        if isinstance(summary, str) and summary.strip():
            return summary.strip()
    return None


CONNECTOR = AshbyConnector()
