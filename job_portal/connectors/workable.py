"""Workable public widget API - no auth.

  list  GET https://apply.workable.com/api/v1/widget/accounts/{account}?details=true

One request returns the account name plus every published job with its full
HTML description, so no per-posting detail call is needed. `telecommuting` is
Workable's remote flag; `locations` carries the full set when a role is listed
in several places.
"""

from __future__ import annotations

from typing import Iterable

from ..http import HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, as_list, looks_remote, normalize_workplace, remote_from_workplace

API = "https://apply.workable.com/api/v1/widget/accounts"


class WorkableConnector:
    ats = "workable"

    def board_url(self, token: str) -> str:
        return f"https://apply.workable.com/{token}/"

    def _fetch(self, http: HttpClient, token: str):
        return http.get(f"{API}/{token}", params={"details": "true"}).json()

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
        company = data.get("name") or company_from_token(token)
        for job in as_list(data.get("jobs")):
            if isinstance(job, dict):
                yield self._to_posting(token, job, company)

    def _to_posting(self, token: str, job: dict, company: str) -> JobPosting:
        html_body = job.get("description") or None
        # `locations` is the multi-location list; city/state/country describe the
        # primary one and are the only thing present on a single-location role.
        locations = []
        for loc in as_list(job.get("locations")):
            if isinstance(loc, dict):
                label = ", ".join(
                    str(loc[k]) for k in ("city", "region", "country") if loc.get(k)
                )
                if label:
                    locations.append(label)
        primary = ", ".join(
            str(job[k]) for k in ("city", "state", "country") if job.get(k)
        )
        if primary and primary not in locations:
            locations.insert(0, primary)

        if job.get("telecommuting") is True:
            workplace, remote = "remote", True
        elif job.get("telecommuting") is False:
            workplace, remote = normalize_workplace(job.get("workplace")), None
            if workplace is None:
                workplace, remote = looks_remote(primary, job.get("title"))
                if workplace is None:
                    workplace, remote = "onsite", False
            else:
                remote = remote_from_workplace(workplace)
        else:
            workplace, remote = looks_remote(primary, job.get("title"))

        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=str(job.get("shortcode") or job.get("id") or job.get("code")),
            title=job.get("title"),
            company_name=company,
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            department=job.get("department") or None,
            team=job.get("function") or None,
            employment_type=job.get("employment_type") or None,
            description_html=html_body,
            description_text=html_to_text(html_body),
            apply_url=job.get("application_url") or job.get("shortlink") or job.get("url"),
            canonical_url=job.get("url") or job.get("shortlink"),
            posted_at=job.get("published_on") or job.get("created_at"),
            updated_at=job.get("published_on") or job.get("created_at"),
            raw=job,
        )


CONNECTOR = WorkableConnector()
