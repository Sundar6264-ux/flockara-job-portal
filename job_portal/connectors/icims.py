"""iCIMS career sites - public, no auth, but NOT a JSON API.

  list   GET https://{token}.icims.com/jobs/search?ss=1&in_iframe=1&pr=N
         (HTML, 0-indexed page number in `pr`, ~20 jobs/page)
  detail GET https://{token}.icims.com/jobs/{id}/{slug}/job?in_iframe=1
         (HTML, embeds a <script type="application/ld+json"> JobPosting block)

Verified against two real, currently-live boards (jobs-roomandboard.icims.com,
careers-quest.icims.com) via a browser's Network tab before writing a line of
this - see docs/DEVELOPMENT.md's "iCIMS" section for the full story. Every path that
looked like it might be a JSON API (`?mode=json`, `/graphql`, ...) returned
the identical HTML shell; iCIMS is a client-rendered SPA whose real data call
isn't reachable without a browser to watch it. What IS reachable with a plain
HTTP client: the list page's own server-rendered HTML (job links, but no
description), and each job's detail page, which embeds a schema.org
JobPosting as JSON-LD - the same structured block Google for Jobs consumes,
so it is a stable, designed-for-scraping channel, not a fragile scrape.
extract_jsonld_jobposting() in base.py does the actual parsing, shared with
any future connector in the same situation.

No shared host, like Workday: every company gets its own icims.com
subdomain (jobs-roomandboard, careers-quest, 7-eleven, ...), which IS the
token. Unlike Workday, Common Crawl actually has this one - a domain-wide
query turned up 93+ real customer subdomains in a single sample - so this
one goes in commoncrawl.py::_HOSTS as `*.icims.com` alongside a bulk
discovery path, not manual-add-only.

No usable change signal in the list, same problem sync.py's StillListed
mechanism already solves for Workday: the list page has no timestamp, only
title/location/pay, so the job's own detail URL (id + slug together) is
used as the fingerprint instead of a real date - see workday.py's own
docstring for the identical reasoning and the identical tradeoff (an edit
that changes neither the id nor the slug will not be picked up until the
connector is asked to re-prove itself). The REAL date (`datePosted`) is
still used for `posted_at`, once a detail fetch actually happens - it's
only the pre-fetch skip check that can't use it, because it isn't visible
until after paying for that fetch.
"""

from __future__ import annotations

import html
import re
from typing import Iterable

from ..http import FetchError, HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, StillListed, extract_jsonld_jobposting, looks_remote

MAX_PAGES = 100                # 2,000 postings; a safety stop, not an expectation
MAX_DETAIL_FETCHES = 150       # per board per run - see smartrecruiters.py for the same idea

_JOB_LINK_RE = re.compile(r'/jobs/(\d+)/([^"/?]+)/job\?in_iframe=1')
# Usually the whole <title>, but not always - some tenants customize it with
# their own prefix ("NYU Jobs - ABU DHABI - Job Listings at NYU"), so this
# looks for the phrase anywhere in the tag rather than anchoring right after
# <title> - confirmed against a real board that has exactly this prefix.
_TITLE_RE = re.compile(r"Job Listings at (.+?)</title>", re.IGNORECASE)


# Tokens whose last listing stopped at MAX_PAGES (see listing_capped).
_CAPPED: set[str] = set()


class IcimsConnector:
    # The most postings list_postings will walk (sync.py): a board this size is
    # only partly listed by design, which is not a sign of a broken sweep.
    def listing_capped(self, token: str) -> bool:
        """Did the last list_postings for this board stop at MAX_PAGES?"""
        return token in _CAPPED

    listing_cap = MAX_PAGES * 20

    ats = "icims"

    def board_url(self, token: str) -> str:
        return f"https://{token}.icims.com/jobs/intro"

    def _list_url(self, token: str, page: int) -> str:
        return f"https://{token}.icims.com/jobs/search?ss=1&in_iframe=1&pr={page}"

    def _job_url(self, token: str, job_id: str, slug: str) -> str:
        return f"https://{token}.icims.com/jobs/{job_id}/{slug}/job?in_iframe=1"

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        try:
            resp = http.get(self._list_url(token, 0))
        except NotFound:
            return None
        except FetchError:
            return None
        page_html = resp.body.decode("utf-8", errors="replace")
        links = _JOB_LINK_RE.findall(page_html)
        title_match = _TITLE_RE.search(page_html)
        if not links and not title_match:
            # Neither a job nor the page's own "Job Listings at X" title -
            # this isn't a real board (could be a 200-with-error-page, which
            # some iCIMS edges return instead of a clean 404).
            return None
        company = html.unescape(title_match.group(1).strip()) if title_match else token
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=company,
            # Best-effort, not exact: this is jobs on page 1 only. A real
            # total isn't exposed anywhere on the list page short of
            # fetching every page, which verify() must never do (see the
            # authoring guide in docs/DEVELOPMENT.md - "never a full posting
            # download"). Undercounts whenever there's more than one page.
            job_count=len(links),
        )

    def list_postings(
        self, http: HttpClient, token: str, skip_detail=None
    ) -> Iterable[JobPosting | StillListed]:
        _CAPPED.discard(token)
        fetched = 0
        seen_any_page = False
        for page in range(MAX_PAGES):
            try:
                resp = http.get(self._list_url(token, page))
            except NotFound:
                if page == 0:
                    raise             # the board itself is gone: sync retires it
                return                # a later page 404ing is the end of the list
            # Any other failure propagates and fails the board for this run.
            # Returning here used to end the listing early, and close_missing
            # then closed every posting on the pages never reached (2026-09-30).
            page_html = resp.body.decode("utf-8", errors="replace")
            links = _JOB_LINK_RE.findall(page_html)
            if not links:
                return
            seen_any_page = True

            for job_id, slug in links:
                detail_url = self._job_url(token, job_id, slug)
                # The detail URL itself is the fingerprint - see the module
                # docstring's "No usable change signal" section.
                if skip_detail is not None and skip_detail(job_id, detail_url, None):
                    yield StillListed(job_id)
                    continue
                if fetched >= MAX_DETAIL_FETCHES:
                    yield StillListed(job_id)
                    continue
                try:
                    detail_resp = http.get(detail_url)
                except NotFound:
                    continue          # pulled between the list and the detail call
                except FetchError:
                    yield StillListed(job_id)   # transient: do not close it
                    continue
                info = extract_jsonld_jobposting(detail_resp.body.decode("utf-8", errors="replace"))
                if info is None:
                    yield StillListed(job_id)
                    continue
                fetched += 1
                yield self._to_posting(token, job_id, detail_url, info)

            if len(links) < 20:
                # Short of a full page - this was the last one. (iCIMS shows
                # "Page N of M" too, but that requires its own regex against
                # text that varies by locale; a short page is a simpler,
                # locale-proof signal that already works the same way a
                # `total <= offset` check does for the JSON-API connectors.)
                return
        # Only reached when every page was walked without the list ending:
        # the board is bigger than MAX_PAGES (sync.py holds its closures).
        _CAPPED.add(token)
        if not seen_any_page:
            return

    def _to_posting(self, token: str, job_id: str, detail_url: str, info: dict) -> JobPosting:
        locations = []
        for place in info.get("jobLocation") or []:
            if not isinstance(place, dict):
                continue
            addr = place.get("address") or {}
            parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
            label = ", ".join(p for p in parts if p and p != "UNAVAILABLE")
            if label and label not in locations:
                locations.append(label)
        workplace, remote = looks_remote(*locations, info.get("title"))

        salary = info.get("baseSalary")
        compensation = None
        if isinstance(salary, dict):
            low, high, currency = salary.get("minValue"), salary.get("maxValue"), salary.get("currency")
            if low and high:
                compensation = f"{low:,.0f} - {high:,.0f} {currency or ''}".strip()
            elif low or high:
                compensation = f"{low or high:,.0f} {currency or ''}".strip()

        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=job_id,
            title=info.get("title"),
            company_name=(info.get("hiringOrganization") or {}).get("name") or company_from_token(token),
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            employment_type=info.get("employmentType"),
            compensation=compensation,
            description_html=info.get("description"),
            description_text=html_to_text(info.get("description")),
            apply_url=info.get("url") or detail_url,
            canonical_url=info.get("url") or detail_url,
            posted_at=info.get("datePosted"),
            # Not a real timestamp - matches workday.py's identical choice
            # and identical reasoning. Kept equal to what list_postings()
            # passes skip_detail as this posting's fingerprint.
            updated_at=detail_url,
            raw=info,
        )


CONNECTOR = IcimsConnector()
