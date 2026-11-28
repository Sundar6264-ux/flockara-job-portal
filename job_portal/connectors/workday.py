"""Workday CXS (Candidate Experience Site) API - public, no auth.

  list   POST https://{tenant}.{datacenter}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
         body {"appliedFacets": {}, "limit": 20, "offset": N, "searchText": ""}
  detail GET  https://{tenant}.{datacenter}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{externalPath}
         (externalPath comes from the list, e.g. "/job/San-Jose/Machine-Learning-Engineer_R171645-1")

Verified against a real board (adobe.wd5.myworkdayjobs.com/external_experienced,
725 live postings) before writing a line of this.

Three pieces of per-company config, not one
--------------------------------------------
Every other connector's "token" is one slug that appears in one shared host
(boards.greenhouse.io/{token}, jobs.lever.co/{token}...). Workday has no
shared host at all - each company gets its OWN subdomain
({tenant}.{datacenter}.myworkdayjobs.com), and the datacenter segment
(wd1, wd3, wd5, wd101...) is assigned per company and not guessable from the
tenant name. Rather than touch the Connector protocol or add a boards.config
column just for this one ATS, all three pieces are packed into one token
string: "{tenant}.{datacenter}:{site}" (e.g. "adobe.wd5:external_experienced").
cli.py's --add already splits on the FIRST colon only
(`ats, token = v.split(":", 1)`), so `--add workday:adobe.wd5:external_experienced`
requires no changes there either.

Onboarding is manual per company (open the real careers page, read tenant/
datacenter/site off its own URL) rather than bulk-discovered via Common Crawl
like the other connectors - there is no single host to mine tokens from, only
thousands of distinct ones. This matches the effort already flagged for this
connector before it was written: real reach, but real per-board setup cost.

No usable change signal in the list response
----------------------------------------------
Every other paginated connector (SmartRecruiters) gets a per-posting
timestamp in its list response, cheap enough to compare against what is
already stored and skip a needless detail fetch. Workday's list gives none -
just title, externalPath, a human string like "Posted 3 Days Ago", and the
requisition id. Using `externalPath` itself as the fingerprint is what makes
skip_detail work at all here: it is stable across sweeps for an unmodified
posting, and Workday visibly changes it (a new numeric suffix) when a
requisition is edited significantly - not a perfect signal, but a real one,
and the only one available without paying for a detail fetch. The tradeoff:
a content-only edit that leaves the path alone will not be picked up until
the connector is asked to prove it wrong. StillListed still means "seen this
run" either way, so a stale description never gets mistaken for a closure.

"Posted N Days Ago" is parsed into an approximate ISO date so the existing
age-cap skip (`skip_detail`'s own `posted_at` check) can work without a
detail fetch either - otherwise every posting past the age cutoff would
still cost a full request before being discarded, on every run, forever.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Iterable

from ..http import FetchError, HttpClient, NotFound
from ..models import JobPosting
from ..util import company_from_token, html_to_text
from .base import BoardInfo, StillListed, as_list, looks_remote

PAGE_SIZE = 20                 # Workday's own cap - confirmed live, 50 returns HTTP 400
MAX_PAGES = 100                # 2,000 postings; a safety stop, not an expectation
# Per board per run - see smartrecruiters.py for the same idea. Configurable since
# discovery started finding Workday sites in bulk (2026-09-26): a first sweep of
# hundreds of new sites drains its backlog over a few runs instead of one long one.
MAX_DETAIL_FETCHES = max(1, int(__import__("os").environ.get("JOBPORTAL_WORKDAY_DETAIL_BUDGET", "60") or 60))

_RELATIVE_POSTED_RE = re.compile(r"posted\s+(today|yesterday|(\d+)\+?\s*day)", re.IGNORECASE)


def _parse_token(token: str) -> tuple[str, str, str] | None:
    """"{tenant}.{datacenter}:{site}" -> (tenant, datacenter, site), or None
    if it doesn't have that shape."""
    if ":" not in token or "." not in token.split(":", 1)[0]:
        return None
    host_part, site = token.split(":", 1)
    tenant, _, datacenter = host_part.rpartition(".")
    if not tenant or not datacenter or not site:
        return None
    return tenant, datacenter, site


def _base_url(tenant: str, datacenter: str) -> str:
    return f"https://{tenant}.{datacenter}.myworkdayjobs.com"


def _parse_relative_posted(text: str | None) -> str | None:
    """"Posted Today" / "Posted 3 Days Ago" / "Posted 30+ Days Ago" -> an
    approximate ISO date, so the age-cap check has something to compare
    without a detail fetch. "30+" parses as exactly 30 - an undercount, not
    an overcount, so a genuinely-older posting is never skipped by mistake
    when the cap sits right at that boundary; it is simply not skipped as
    early as it could have been, which costs a request, not correctness."""
    if not text:
        return None
    m = _RELATIVE_POSTED_RE.search(text)
    if not m:
        return None
    word = m.group(1).lower()
    if word == "today":
        days = 0
    elif word == "yesterday":
        days = 1
    else:
        days = int(m.group(2))
    when = datetime.now(timezone.utc) - timedelta(days=days)
    return when.replace(microsecond=0).isoformat().replace("+00:00", "Z")


# Tokens whose last listing stopped at MAX_PAGES (see listing_capped).
_CAPPED: set[str] = set()


class WorkdayConnector:
    # The most postings list_postings will walk (sync.py): a board this size is
    # only partly listed by design, which is not a sign of a broken sweep.
    def listing_capped(self, token: str) -> bool:
        """Did the last list_postings for this board stop at MAX_PAGES?"""
        return token in _CAPPED

    listing_cap = MAX_PAGES * PAGE_SIZE

    ats = "workday"

    def board_url(self, token: str) -> str:
        parsed = _parse_token(token)
        if not parsed:
            return ""
        tenant, datacenter, site = parsed
        return f"{_base_url(tenant, datacenter)}/{site}"

    def _api(self, tenant: str, datacenter: str, site: str) -> str:
        return f"{_base_url(tenant, datacenter)}/wday/cxs/{tenant}/{site}"

    def _page(self, http: HttpClient, api: str, offset: int) -> dict:
        return http.post_json(
            f"{api}/jobs",
            {"appliedFacets": {}, "limit": PAGE_SIZE, "offset": offset, "searchText": ""},
        ).json()

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        parsed = _parse_token(token)
        if not parsed:
            return None
        tenant, datacenter, site = parsed
        try:
            data = self._page(http, self._api(tenant, datacenter, site), 0)
        except NotFound:
            return None
        except FetchError:
            # Workday answers a bad SITE with 404 (-> NotFound above) but a
            # bad TENANT with 422 (-> FetchError, not NotFound, in http.py's
            # generic 4xx handling) - both mean "not a board", just via
            # different status codes on this one ATS.
            return None
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or "jobPostings" not in data:
            return None
        try:
            total = int(data.get("total") or 0)
        except (TypeError, ValueError):
            total = len(as_list(data.get("jobPostings")))
        return BoardInfo(
            token=token,
            canonical_url=self.board_url(token),
            company_name=company_from_token(tenant),
            job_count=total,
        )

    def list_postings(
        self, http: HttpClient, token: str, skip_detail=None
    ) -> Iterable[JobPosting | StillListed]:
        _CAPPED.discard(token)
        parsed = _parse_token(token)
        if not parsed:
            return
        tenant, datacenter, site = parsed
        api = self._api(tenant, datacenter, site)
        fallback_name = company_from_token(tenant)

        fetched = 0
        offset = 0
        total = 0
        listed: set[str] = set()
        for _ in range(MAX_PAGES):
            # No try/except here, deliberately - matches smartrecruiters.py's
            # own pagination loop, which has none either. A page-fetch
            # failure must propagate up to sync.py's per-board exception
            # handler and fail the WHOLE board for this run, not be caught
            # and silently truncate the list here: swallowing it would let
            # this generator return early with only the postings seen so
            # far, and sync.py's close_missing would then treat every
            # posting on the pages never reached as no-longer-listed and
            # close them - a real board full of still-open roles wiped out
            # by one transient network blip on page 3 of 10. Letting the
            # exception propagate means the board is recorded as a failed
            # sweep instead, with nothing closed, and picked up again next
            # run - the only correctness-preserving choice here. (A per-
            # POSTING detail-fetch failure below is a different case:
            # skipping just that one posting via StillListed, the same
            # pattern smartrecruiters.py's own detail fetch already uses.)
            try:
                data = self._page(http, api, offset)
            except NotFound:
                raise
            except FetchError as exc:
                # A deleted tenant answers 422 on the very first page. Discovery
                # already reads that as "not a board" (verify above); the sweep
                # must too, or the run fails every day until the board has
                # failed eight times (2026-09-30).
                if offset == 0 and "HTTP 422" in str(exc):
                    raise NotFound(str(exc)) from exc
                raise
            if not isinstance(data, dict):
                return
            postings = as_list(data.get("jobPostings"))
            if not postings:
                return
            # Past the end Workday serves page 0 again instead of an empty page,
            # and later pages may report total 0. A page with nothing new is the
            # end of the list (2026-09-30: boards counted 41 for 21 postings).
            paths = {i.get("externalPath") for i in postings if isinstance(i, dict) and i.get("externalPath")}
            if paths and paths <= listed:
                return
            listed |= paths

            for item in postings:
                if not isinstance(item, dict):
                    continue
                external_path = item.get("externalPath") or ""
                if not external_path:
                    continue
                # externalPath itself is the identity AND the fingerprint -
                # see the module docstring for why the list has nothing
                # better to offer.
                external_id = external_path
                approx_posted = _parse_relative_posted(item.get("postedOn"))

                if skip_detail is not None and skip_detail(external_id, external_path, approx_posted):
                    yield StillListed(external_id)
                    continue
                if fetched >= MAX_DETAIL_FETCHES:
                    yield StillListed(external_id)
                    continue
                try:
                    detail = http.get(f"{api}{external_path}").json()
                except NotFound:
                    continue          # pulled between the list and the detail call
                except (FetchError, ValueError, TypeError):
                    yield StillListed(external_id)   # transient: do not close it
                    continue
                if not isinstance(detail, dict) or "jobPostingInfo" not in detail:
                    yield StillListed(external_id)
                    continue
                fetched += 1
                yield self._to_posting(token, item, detail["jobPostingInfo"], fallback_name)

            offset += len(postings)
            try:
                total = int(data.get("total") or 0) or total     # later pages may say 0
            except (TypeError, ValueError):
                pass
            if total and offset >= total:
                return

        # Only reached when every page was walked without the list ending:
        # the board is bigger than MAX_PAGES (sync.py holds its closures).
        _CAPPED.add(token)

    def _to_posting(self, token: str, item: dict, info: dict, fallback_name: str) -> JobPosting:
        primary = info.get("location")
        locations = [primary] if primary else []
        for extra in as_list(info.get("additionalLocations")):
            if extra and extra not in locations:
                locations.append(extra)
        workplace, remote = looks_remote(*locations, info.get("title"))

        html_body = info.get("jobDescription") or None
        req_id = info.get("jobReqId")

        return JobPosting(
            source_ats=self.ats,
            board_token=token,
            external_id=item.get("externalPath") or "",
            title=info.get("title") or item.get("title"),
            company_name=fallback_name,
            locations=locations,
            remote=remote,
            workplace_type=workplace,
            employment_type=info.get("timeType"),
            description_html=html_body,
            description_text=html_to_text(html_body),
            apply_url=info.get("externalUrl"),
            canonical_url=info.get("externalUrl"),
            posted_at=info.get("startDate"),
            # Not a real timestamp - see the module docstring's "No usable
            # change signal" section. Kept equal to what list_postings()
            # passes skip_detail as this posting's fingerprint, since sync.py
            # compares the two directly on every later sweep.
            updated_at=item.get("externalPath") or "",
            raw={"list": item, "detail": info, "req_id": req_id},
        )


CONNECTOR = WorkdayConnector()
