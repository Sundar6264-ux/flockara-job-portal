"""Mine the Common Crawl URL index for candidate board tokens.

For each ATS we know the host and the path shape its public boards live at, so
one index query per host yields thousands of `{host}/{token}` URLs already
seen in the wild. We extract the token, dedupe, and hand the list to the
connector's verify() to confirm which are live.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import parse_qs, urlparse

from ..http import CircuitOpen, FetchError, HttpClient

# public board host -> the ATS whose connector can verify tokens found there
_HOSTS: dict[str, str] = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "apply.workable.com": "workable",
    "jobs.smartrecruiters.com": "smartrecruiters",
}

# Same idea, but for an ATS with no single shared host - every customer gets
# their OWN subdomain of this suffix, and the subdomain itself (not a path
# segment) is the token. Workday has a similar shape but a three part token,
# so it has its own parser below (_workday_token). iCIMS: a domain-wide query found 93+ real
# customer subdomains in a single sample - so it gets the bulk-discovery
# treatment the other five already have, via a differently-shaped CDX query
# (`matchType=domain` on the bare suffix, not `{host}/*`) than _HOSTS uses.
_SUFFIX_HOSTS: dict[str, str] = {
    "icims.com": "icims",
}

# Workday: every customer has {tenant}.{datacenter}.myworkdayjobs.com and one or
# more career sites as the first path segment (after an optional locale). The
# connector's token packs all three: "{tenant}.{datacenter}:{site}". The note
# above said a domain-wide query "turned up nothing usable"; that was a single
# page of an old crawl. Paging the whole 2026 index finds about 2,000 tenant and
# site pairs (owner request, 2026-09-26: more job sources).
_WORKDAY_SUFFIX = "myworkdayjobs.com"
_WORKDAY_HOST_RE = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$")
_WORKDAY_LOCALE_RE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$", re.IGNORECASE)
_WORKDAY_RESERVED = {"wday", "robots.txt", "sitemap.xml", "favicon.ico", "login", "userhome", "job", "jobs"}

# Subdomains of a _SUFFIX_HOSTS domain that are the vendor's own, not a
# customer's - would otherwise look like a token. "" covers the bare domain
# itself (icims.com with no subdomain at all). www is load-balanced across
# a numbered series (www, www2, www3, www4, ... all confirmed 301-redirect
# infrastructure, not customer boards) - the regex catches the whole series
# instead of extending this set by one every time a new number turns up in
# a fresh crawl.
_RESERVED_SUBDOMAINS = {"community", "careers", ""}
_RESERVED_SUBDOMAIN_RE = re.compile(r"^www\d*$")

# First-path-segment values that are part of the ATS's own URL scheme rather
# than a customer's board token. "j" is Workable's per-job short link
# (apply.workable.com/j/{code}), which would otherwise look like a board.
_RESERVED = {
    "embed", "api", "v1", "v0", "static", "assets", "favicon.ico", "",
    "j", "search", "company", "companies", "jobs", "job", "robots.txt",
    "sitemap.xml", "login", "signup", "account", "privacy", "terms",
}


def _token_from_url(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    netloc = parsed.netloc.lower()

    ats = _HOSTS.get(netloc)
    if ats:
        # greenhouse embed form: /embed/job_board?for=TOKEN
        if "for" in parse_qs(parsed.query):
            token = parse_qs(parsed.query)["for"][0].strip().lower()
            return (ats, token) if token and token not in _RESERVED else None
        segments = [s for s in parsed.path.split("/") if s]
        if not segments:
            return None
        token = segments[0].strip().lower()
        if token in _RESERVED or len(token) > 64 or "." in token:
            return None
        return ats, token

    if netloc.endswith("." + _WORKDAY_SUFFIX):
        return _workday_token(netloc, parsed.path)
    return _token_from_suffix_url(netloc)


def _workday_token(netloc: str, path: str) -> tuple[str, str] | None:
    """"adobe.wd5.myworkdayjobs.com" + "/en-US/external_experienced/job/..." ->
    ("workday", "adobe.wd5:external_experienced"). Internal career sites need an
    employee login, so they are skipped rather than verified and dropped."""
    m = _WORKDAY_HOST_RE.match(netloc.split(":")[0])
    if not m:
        return None
    segments = [seg for seg in path.split("/") if seg]
    if segments and _WORKDAY_LOCALE_RE.match(segments[0]):
        segments = segments[1:]
    if not segments:
        return None
    site = segments[0]
    low = site.lower()
    if low in _WORKDAY_RESERVED or "internal" in low or len(site) > 80 or not re.fullmatch(r"[A-Za-z0-9_-]+", site):
        return None
    return "workday", f"{m.group(1)}.{m.group(2)}:{site}"


def _token_from_suffix_url(netloc: str) -> tuple[str, str] | None:
    """netloc form: the subdomain itself is the token, not a path segment -
    see _SUFFIX_HOSTS. "jobs-roomandboard.icims.com" -> ("icims",
    "jobs-roomandboard")."""
    for suffix, ats in _SUFFIX_HOSTS.items():
        if netloc == suffix:
            token = ""  # bare domain, no subdomain - filtered below
        elif netloc.endswith("." + suffix):
            token = netloc[: -(len(suffix) + 1)]
        else:
            continue
        # A real customer token is one label (hyphens, digits - every
        # example seen is like this: jobs-roomandboard, 7-eleven,
        # 1stheritage-curo). A dot means a nested sub-subdomain instead,
        # e.g. www.australia-aon.icims.com - some other "www"-family
        # mirror, same idea as the plain www(N) case above, just one level
        # deeper - not a second, distinct customer board.
        if (
            token in _RESERVED_SUBDOMAINS
            or _RESERVED_SUBDOMAIN_RE.match(token)
            or "." in token
            or len(token) > 64
        ):
            return None
        return ats, token
    return None


def resolve_indexes(http: HttpClient, log: logging.Logger, spec: str) -> list[str]:
    """JOBPORTAL_CC_INDEX: a crawl id ("CC-MAIN-2026-39"), a comma list, or
    "auto" / "auto:N" for the newest N crawls (default 2). Production read one
    crawl from December 2024 until 2026-09-26; companies that adopted an ATS since
    were invisible."""
    spec = (spec or "auto").strip()
    if not spec.lower().startswith("auto"):
        return [s.strip() for s in spec.split(",") if s.strip()]
    try:
        n = max(1, int(spec.split(":", 1)[1])) if ":" in spec else 2
    except ValueError:
        n = 2
    try:
        resp = http.get("https://index.commoncrawl.org/collinfo.json", conditional=False)
        ids = [c["id"] for c in json.loads(resp.body) if str(c.get("id", "")).startswith("CC-MAIN-")]
    except (FetchError, ValueError, KeyError, TypeError) as exc:
        log.warning("could not list common crawl indexes (%s); nothing to query", exc)
        return []
    return ids[:n]


def candidate_tokens(
    http: HttpClient,
    log: logging.Logger,
    cc_index: str,
    per_host_limit: int,
    ats_filter: set[str] | None = None,
) -> dict[str, set[str]]:
    """Return {ats: {token, ...}} harvested from the index.

    Every page of every query is read. The index is sorted by URL, so reading
    only the first `limit` rows (as this did until 2026-09-26) only ever saw
    tokens early in the alphabet: every Greenhouse board in the store started
    with a digit or a to c. `per_host_limit` now caps URLs per host per crawl
    across all pages, as a safety stop."""
    out: dict[str, set[str]] = {}
    queries: list[tuple[str, dict, str]] = []
    for host, ats in _HOSTS.items():
        if not ats_filter or ats in ats_filter:
            queries.append((ats, {"url": f"{host}/*"}, host))
    for suffix, ats in _SUFFIX_HOSTS.items():
        if not ats_filter or ats in ats_filter:
            queries.append((ats, {"url": suffix, "matchType": "domain"}, suffix))
    if not ats_filter or "workday" in ats_filter:
        queries.append(("workday", {"url": _WORKDAY_SUFFIX, "matchType": "domain"}, _WORKDAY_SUFFIX))

    budget = {"left": WAIT_BUDGET}
    for index in resolve_indexes(http, log, cc_index):
        index_url = f"https://index.commoncrawl.org/{index}-index"
        for ats, params, label in queries:
            _query_and_collect(http, log, index_url, out, ats, params=params,
                               label=f"{index} {label}", limit=per_host_limit, budget=budget)
    return out


# The index answers 504 under load, five failures in a row open the HTTP client's circuit for its cooldown, and
# every later query then failed at once: the runs of 2026-10-02 and 2026-10-05 harvested nothing (82 boards
# verified on 10-05 instead of about 12,000). A query that meets an open circuit now waits for it to close and
# tries again, within a run-wide budget, so a slow hour costs minutes instead of the whole run.
WAIT_BUDGET = 1200.0
_sleep = time.sleep


def _wait_for_circuit(http, log, label: str, budget: dict | None) -> bool:
    """True after waiting out an open circuit; False when there is no budget left or nothing to wait for."""
    left = getattr(http, "cooldown_left", lambda: 0.0)()
    if budget is None or left <= 0 or budget["left"] < left + 1:
        return False
    log.info("common crawl circuit open at %s; waiting %.0fs (%.0fs of waiting left this run)", label, left + 1, budget["left"])
    _sleep(left + 1)
    budget["left"] -= left + 1
    return True


def _query_and_collect(
    http: HttpClient, log: logging.Logger, index_url: str,
    out: dict[str, set[str]], ats: str, *, params: dict, label: str, limit: int = 0, budget: dict | None = None,
) -> None:
    base = {**params, "output": "json"}
    while True:
        try:
            info = http.get(index_url, params={**base, "showNumPages": "true"}, conditional=False)
            pages = int(json.loads(info.body).get("pages") or 0)
            break
        except CircuitOpen as exc:
            if _wait_for_circuit(http, log, label, budget):
                continue
            log.warning("common crawl page count failed for %s: %s", label, exc)
            return
        except (FetchError, ValueError, TypeError, AttributeError) as exc:
            log.warning("common crawl page count failed for %s: %s", label, exc)
            return
    found = 0
    for page in range(pages):
        try:
            try:
                resp = http.get(index_url, params={**base, "page": page, "fl": "url"}, conditional=False)
            except CircuitOpen:
                if not _wait_for_circuit(http, log, f"{label} page {page}", budget):
                    raise
                resp = http.get(index_url, params={**base, "page": page, "fl": "url"}, conditional=False)
        except FetchError as exc:
            # The index drops big pages now and then; the rest still count.
            log.warning("common crawl %s page %d failed: %s", label, page, exc)
            continue
        for line in resp.body.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            hit = _token_from_url(record.get("url", ""))
            if hit and hit[0] == ats:
                out.setdefault(hit[0], set()).add(hit[1])
            found += 1
            if limit and found >= limit:
                break
        if limit and found >= limit:
            break
    log.info("common crawl %s: %d urls over %d pages -> %d %s tokens so far",
             label, found, pages, len(out.get(ats, ())), ats)
