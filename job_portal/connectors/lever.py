"""Lever Postings API - public, no auth.

  list  GET https://api.lever.co/v0/postings/{token}?mode=json

One request returns every posting. `createdAt` is epoch millis. Full text is
`description` (HTML) + each entry in `lists` + `additional`. `workplaceType`
gives remote / on-site / hybrid directly.
"""

from __future__ import annotations

from typing import Iterable

from ..http import HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import (
    BoardInfo,
    as_list,
    epoch_ms_to_iso,
    looks_remote,
    normalize_workplace,
    remote_from_workplace,
)

API = "https://api.lever.co/v0/postings"


def _display_name(token: str) -> str:
    return company_from_token(token)


class LeverConnector:
    ats = "lever"

    def board_url(self, token: str) -> str:
        return f"https://jobs.lever.co/{token}"

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        try:
            data = http.get(f"{API}/{token}", params={"mode": "json"}).json()
        except NotFound:
            return None
        except (ValueError, TypeError):
            return None
        if not isinstance(data, list):
            return None
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=_display_name(token),
            job_count=len(data),
        )

    def list_postings(self, http: HttpClient, token: str, skip_detail=None) -> Iterable[JobPosting]:
        data = http.get(f"{API}/{token}", params={"mode": "json"}).json()
        if not isinstance(data, list):
            return
        for job in data:
            if isinstance(job, dict):
                yield self._to_posting(token, job)

    def _to_posting(self, token: str, job: dict) -> JobPosting:
        cats = job.get("categories") or {}
        html_parts = [job.get("description") or ""]
        for entry in as_list(job.get("lists")):
            label = entry.get("text")
            body = entry.get("content") or ""
            html_parts.append(f"<h3>{label}</h3>{body}" if label else body)
        if job.get("additional"):
            html_parts.append(job["additional"])
        full_html = "\n".join(p for p in html_parts if p) or None

        primary = cats.get("location")
        locations = [
            loc for loc in dict.fromkeys([primary, *as_list(cats.get("allLocations"))]) if loc
        ]

        workplace = normalize_workplace(job.get("workplaceType"))
        remote = remote_from_workplace(workplace)
        if workplace is None:  # "unspecified" - fall back to the location text
            workplace, remote = looks_remote(primary)

        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=str(job.get("id")),
            title=job.get("text"),
            company_name=_display_name(token),
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            team=cats.get("team"),
            department=cats.get("department"),
            employment_type=cats.get("commitment"),
            description_html=full_html,
            description_text=html_to_text(full_html),
            apply_url=job.get("applyUrl") or job.get("hostedUrl"),
            canonical_url=job.get("hostedUrl"),
            posted_at=epoch_ms_to_iso(job.get("createdAt")),
            # Lever exposes no separate modified timestamp; createdAt is the
            # only handle it gives, so both columns carry it.
            updated_at=epoch_ms_to_iso(job.get("createdAt")),
            raw=job,
        )


CONNECTOR = LeverConnector()
