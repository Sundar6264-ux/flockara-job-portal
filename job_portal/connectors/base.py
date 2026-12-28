"""Connector interface. A connector turns one ATS's board payload into
JobPosting records and can cheaply verify that a candidate token is a live
board. Register each one in CONNECTORS at the bottom of connectors/__init__.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Protocol

from ..http import HttpClient
from ..models import JobPosting


@dataclass
class StillListed:
    """Yielded instead of a JobPosting for a posting that is still on the board
    and already stored unchanged.

    Some ATSs (SmartRecruiters) put no description in their list response, so
    building a full JobPosting costs one extra HTTP request *per posting*. At
    one request per second that is eight minutes for a 500-role board, every
    sweep, forever. This marker lets such a connector say "still there, nothing
    new" for postings it can already see are unchanged: the sweep counts the id
    as seen (so it is not closed) and skips the fetch entirely, leaving the
    steady-state cost proportional to what actually changed.
    """
    external_id: str


@dataclass
class BoardInfo:
    token: str
    canonical_url: str
    company_name: str | None
    job_count: int


class Connector(Protocol):
    ats: str

    def board_url(self, token: str) -> str: ...

    def verify(self, http: HttpClient, token: str) -> BoardInfo | None:
        """Return a BoardInfo if `token` resolves to a live board, else None.
        Should be as cheap as the ATS allows (a HEAD-equivalent, or one small
        GET), never a full posting download.

        Return None ONLY for a definitive "not a board" (404, or a payload of
        the wrong shape). Let a transient FetchError propagate so the caller can
        tell "gone" from "try again later"."""
        ...

    def list_postings(
        self, http: HttpClient, token: str, skip_detail=None
    ) -> Iterable[JobPosting | StillListed]:
        """Yield every currently-listed posting for the board.

        `skip_detail(external_id, fingerprint, posted_at) -> bool` is an
        optional callback for connectors whose list response has no
        description. It answers "would fetching the full record be wasted?" -
        true when the store already holds this posting unchanged, or when it is
        older than the ingest age cap and would be discarded anyway. All that
        policy lives in the sweep; the connector only has to ask.

        Connectors whose list response already carries everything ignore it.
        """
        ...


def epoch_ms_to_iso(value) -> str | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# Each ATS spells its workplace field differently ("OnSite", "on-site",
# "IN_OFFICE"...). Everything lands on one of three values so the dashboard can
# filter on it, because "remote" must mean remote - Ashby's own isRemote flag,
# for instance, is true for hybrid roles too.
_WORKPLACE = {
    "remote": "remote",
    "fullyremote": "remote",
    "remotefirst": "remote",
    "hybrid": "hybrid",
    "onsite": "onsite",
    "inoffice": "onsite",
    "office": "onsite",
    "inperson": "onsite",
}


def normalize_workplace(value: str | None) -> str | None:
    if not value:
        return None
    key = "".join(ch for ch in value.lower() if ch.isalnum())
    return _WORKPLACE.get(key)


def remote_from_workplace(workplace_type: str | None) -> bool | None:
    """True only for fully remote. Hybrid is explicitly not remote."""
    if workplace_type is None:
        return None
    return workplace_type == "remote"


def looks_remote(*text: str | None) -> tuple[str | None, bool | None]:
    """Best-effort workplace inference for an ATS that only gives free-text
    locations (Greenhouse). Returns (workplace_type, remote). Absence of the
    word "remote" is not evidence of on-site, so that case stays unknown."""
    joined = " ".join(t for t in text if t).lower()
    if not joined:
        return None, None
    if "hybrid" in joined:
        return "hybrid", False
    if "remote" in joined:
        return "remote", True
    return None, None


def as_list(value) -> list:
    """`payload.get(key, [])` still returns None when the key exists with a
    null value - which several of these APIs do. This never returns None."""
    return value if isinstance(value, list) else []


_JSONLD_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def extract_jsonld_jobposting(html: str) -> dict | None:
    """Pull the schema.org JobPosting block out of a job detail page's HTML.

    icims.py and any future ATS that renders plain HTML instead of a JSON
    API (no REST endpoint reachable without a real browser - confirmed for
    iCIMS and JazzHR both, see docs/DEVELOPMENT.md's "Evaluated and not shipped")
    still embeds this: Google for Jobs and similar crawlers require it, so
    it is a stable, designed-for-scraping data channel rather than a
    fragile reverse-engineered one. A page can carry more than one
    <script type="application/ld+json"> block (an Organization block
    alongside the job one is common) - this returns the first block whose
    parsed @type is exactly "JobPosting", not just the first block found.
    """
    for match in _JSONLD_RE.finditer(html):
        try:
            data = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None
