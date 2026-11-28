"""SmartRecruiters Posting API - public, no auth.

  list   GET https://api.smartrecruiters.com/v1/companies/{id}/postings?limit=100&offset=N
  detail GET https://api.smartrecruiters.com/v1/companies/{id}/postings/{postingId}

Unlike the other connectors, the list response carries **no description** - it
has to be fetched per posting. That is the expensive part and shapes this whole
module:

  * `releasedDate` from the list is used as a fingerprint. A posting the store
    already holds with the same value cannot have changed, so it is reported as
    StillListed and no detail request is made. Steady-state cost is therefore
    proportional to what actually changed, not to board size.
  * Even so, a first sweep of a large enterprise board would be thousands of
    requests at one per second. `MAX_DETAIL_FETCHES` caps how many are done per
    board per run; the remainder are reported StillListed (present, just not
    fetched yet) so they are never mistaken for closures, and the next run
    picks up where this one stopped.

`location` carries explicit `remote` and `hybrid` booleans, so workplace type
is known without touching the detail endpoint.
"""

from __future__ import annotations

from typing import Iterable

from ..http import FetchError, HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, StillListed, as_list

API = "https://api.smartrecruiters.com/v1/companies"

PAGE_SIZE = 100
MAX_PAGES = 40                 # 4,000 postings; a safety stop, not an expectation
MAX_DETAIL_FETCHES = 150       # per board per run - see the module docstring

# Rendered in the order SmartRecruiters shows them on the posting page, so the
# exported description reads the way a candidate would encounter it.
_SECTION_ORDER = (
    "companyDescription",
    "jobDescription",
    "qualifications",
    "additionalInformation",
)


# Tokens whose last listing stopped at MAX_PAGES (see listing_capped).
_CAPPED: set[str] = set()


class SmartRecruitersConnector:
    # The most postings list_postings will walk (sync.py): a board this size is
    # only partly listed by design, which is not a sign of a broken sweep.
    def listing_capped(self, token: str) -> bool:
        """Did the last list_postings for this board stop at MAX_PAGES?"""
        return token in _CAPPED

    listing_cap = MAX_PAGES * PAGE_SIZE

    ats = "smartrecruiters"

    def board_url(self, token: str) -> str:
        return f"https://jobs.smartrecruiters.com/{token}"

    def _page(self, http: HttpClient, token: str, offset: int) -> dict:
        return http.get(
            f"{API}/{token}/postings", params={"limit": PAGE_SIZE, "offset": offset}
        ).json()

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        try:
            data = http.get(f"{API}/{token}/postings", params={"limit": 1}).json()
        except NotFound:
            return None
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or "content" not in data:
            return None
        content = as_list(data.get("content"))
        company = None
        if content and isinstance(content[0].get("company"), dict):
            company = content[0]["company"].get("name")
        try:
            total = int(data.get("totalFound") or len(content))
        except (TypeError, ValueError):
            total = len(content)
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=company or company_from_token(token),
            job_count=total,
        )

    def list_postings(
        self, http: HttpClient, token: str, skip_detail=None
    ) -> Iterable[JobPosting | StillListed]:
        _CAPPED.discard(token)
        fetched = 0
        offset = 0
        for _ in range(MAX_PAGES):
            data = self._page(http, token, offset)
            if not isinstance(data, dict):
                return
            content = as_list(data.get("content"))
            if not content:
                return
            for item in content:
                if not isinstance(item, dict):
                    continue
                external_id = str(item.get("id") or "")
                if not external_id:
                    continue
                fingerprint = item.get("releasedDate") or ""

                if skip_detail is not None and skip_detail(external_id, fingerprint, fingerprint):
                    # Already stored unchanged, or too old to keep. Either way
                    # the detail request would buy nothing.
                    yield StillListed(external_id)
                    continue
                if fetched >= MAX_DETAIL_FETCHES:
                    # Out of budget this run. Still on the board, so report it as
                    # present rather than letting close_missing bury it.
                    yield StillListed(external_id)
                    continue
                try:
                    detail = http.get(f"{API}/{token}/postings/{external_id}").json()
                except NotFound:
                    continue          # pulled between the list and the detail call
                except (FetchError, ValueError, TypeError):
                    yield StillListed(external_id)   # transient: do not close it
                    continue
                fetched += 1
                yield self._to_posting(token, item, detail if isinstance(detail, dict) else {})

            offset += len(content)
            try:
                total = int(data.get("totalFound") or 0)
            except (TypeError, ValueError):
                total = 0
            if offset >= total:
                return

        # Only reached when every page was walked without the list ending:
        # the board is bigger than MAX_PAGES (sync.py holds its closures).
        _CAPPED.add(token)

    def _to_posting(self, token: str, item: dict, detail: dict) -> JobPosting:
        loc = item.get("location") or detail.get("location") or {}
        label = loc.get("fullLocation") or ", ".join(
            str(loc[k]) for k in ("city", "region", "country") if loc.get(k)
        )
        if loc.get("remote"):
            workplace, remote = "remote", True
        elif loc.get("hybrid"):
            workplace, remote = "hybrid", False
        elif label:
            workplace, remote = "onsite", False
        else:
            workplace, remote = None, None

        sections = ((detail.get("jobAd") or {}).get("sections") or {})
        parts = []
        for key in _SECTION_ORDER:
            block = sections.get(key)
            if isinstance(block, dict) and block.get("text"):
                title = block.get("title")
                parts.append(f"<h3>{title}</h3>{block['text']}" if title else block["text"])
        html_body = "\n".join(parts) or None

        company = (item.get("company") or {}).get("name") or token
        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=str(item.get("id")),
            title=item.get("name") or detail.get("name"),
            company_name=company,
            locations=[label] if label else [],
            remote=remote,
            workplace_type=workplace,
            department=(item.get("department") or {}).get("label") or None,
            team=(item.get("function") or {}).get("label") or None,
            employment_type=(item.get("typeOfEmployment") or {}).get("label") or None,
            description_html=html_body,
            description_text=html_to_text(html_body),
            apply_url=detail.get("applyUrl") or detail.get("postingUrl"),
            canonical_url=detail.get("postingUrl") or detail.get("applyUrl"),
            posted_at=item.get("releasedDate"),
            # The sync layer compares this against the list fingerprint to decide
            # whether a detail fetch can be skipped next time - keep them equal.
            updated_at=item.get("releasedDate"),
            raw={"list": item, "detail": detail},
        )


CONNECTOR = SmartRecruitersConnector()
