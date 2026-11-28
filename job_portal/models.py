"""The normalized posting record. Every connector's job is to turn a source
ATS payload into one of these. This shape is the integration contract other
apps depend on: fields may be added, never removed or repurposed.
"""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from dataclasses import dataclass, field, fields
from typing import Any

from .geo import infer_countries
from .util import html_to_text
from .workauth import classify as classify_work_auth

# Fields that make up a posting's identity for change detection. `last_seen_at`,
# `first_seen_at` and bookkeeping columns are deliberately excluded - re-seeing
# an unchanged posting must not count as a revision.
HASHED_FIELDS = (
    "title",
    "company_name",
    "locations",
    "remote",
    "workplace_type",
    "team",
    "department",
    "employment_type",
    "description_text",
    "compensation",
    "apply_url",
    "canonical_url",
)


# "$108K – $200K • Offers Equity", "CA$166.6K – CA$182K", "$146,600 – $233,975",
# "£32K - £35K". A currency prefix, a number with optional , . and a K/M suffix.
_MONEY_RE = re.compile(
    r"(?P<cur>(?:[A-Z]{1,3}\s*)?[$£€₹¥]|\b(?:USD|EUR|GBP|CAD|AUD|INR|SEK|NOK|DKK|CHF|PLN|JPY|SGD|NZD|HKD|AED|ZAR|BRL|MXN|CZK|RON|HUF)\b)?"
    r"\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<mult>[KkMm])?",
)
_MULT = {"k": 1_000, "m": 1_000_000}

# Below this a figure is an hourly or daily rate, not an annual salary. Storing
# "$0.06/hour" as a salary of 0 would make any range filter nonsense, so those
# are left NULL rather than guessed at.
_MIN_PLAUSIBLE_ANNUAL = 1_000


def parse_compensation(text: str | None) -> tuple[int | None, int | None, str | None]:
    """(low, high, currency) in whole units from a free-text pay range.

    Best-effort and deliberately conservative: anything it cannot read as an
    annual figure comes back as None, because a wrong number here silently
    filters real jobs out of someone's search.
    """
    if not text:
        return None, None, None
    # Only the part before the bullet separators - the rest is "Offers Equity",
    # "70/30 split" and similar, whose numbers are not pay.
    head = re.split(r"[•|]", text)[0]
    values: list[int] = []
    currency = None
    for match in _MONEY_RE.finditer(head):
        raw = match.group("num").replace(",", "")
        try:
            amount = float(raw)
        except ValueError:
            continue
        mult = match.group("mult")
        if mult:
            amount *= _MULT[mult.lower()]
        if currency is None and match.group("cur"):
            currency = match.group("cur").strip().replace(" ", "")
        values.append(int(round(amount)))
    values = [v for v in values if v >= _MIN_PLAUSIBLE_ANNUAL]
    if not values:
        return None, None, None
    return min(values), max(values), currency


_FINGERPRINT_WS_RE = re.compile(r"\s+")


def _fingerprint_normalize(value: str | None) -> str:
    """Lowercase, whitespace-collapsed form for dedupe_fingerprint() -
    trivial formatting differences (extra spaces, case) must never split
    what is otherwise the same posting into two fingerprint groups."""
    return _FINGERPRINT_WS_RE.sub(" ", (value or "").strip().lower())


def normalize_hash_value(name: str, value):
    """Put a field into the single canonical form used for change detection.

    Accepts either side of the comparison - a live JobPosting attribute (list,
    bool) or the stored column (JSON string, int) - so the hash and the
    changed-field diff can never disagree about what "the same" means.
    """
    if name == "locations":
        if isinstance(value, str):
            try:
                value = json.loads(value or "[]")
            except ValueError:
                value = []
        # Order-insensitive: Greenhouse returns a job's offices in no guaranteed
        # order, and hashing the raw order logs a revision when nothing changed.
        return sorted(value or [])
    if name == "remote":
        return None if value is None else bool(value)
    if isinstance(value, str):
        return " ".join(value.split())   # whitespace-only edits are not changes
    return value


@dataclass
class JobPosting:
    source_ats: str
    board_token: str
    external_id: str
    title: str | None = None
    company_name: str | None = None
    locations: list[str] = field(default_factory=list)
    remote: bool | None = None
    workplace_type: str | None = None   # remote | hybrid | onsite
    team: str | None = None
    department: str | None = None
    employment_type: str | None = None
    description_html: str | None = None
    description_text: str | None = None
    compensation: str | None = None
    apply_url: str | None = None
    canonical_url: str | None = None
    posted_at: str | None = None
    updated_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def hash_payload(self) -> dict[str, Any]:
        """The canonical form the content hash is taken over. Exposed so the
        revision diff can compare like with like."""
        return {name: normalize_hash_value(name, getattr(self, name)) for name in HASHED_FIELDS}

    def content_hash(self) -> str:
        blob = json.dumps(self.hash_payload(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def dedupe_fingerprint(self) -> str:
        """Groups location/requisition variants of the same underlying job
        into one canonical fingerprint - deliberately excluding `locations`,
        `apply_url` and `canonical_url` (which content_hash() includes, and
        which genuinely differ per location variant by design), so one role
        cross-posted to 100 cities collapses to one fingerprint instead of
        100 distinct ones. Real bug (2026-09-11 QA audit, live corpus): with
        no clustering at all, one company's single role occupied 101 result
        rows for different city-specific posting ids, and 115 of the first
        200 results under one real filter set were duplicate title+company
        pairs. `search.py`'s search()/search_count() group on this column
        before ranking and before the result limit - see that module."""
        parts = {
            "company": _fingerprint_normalize(self.company_name),
            "title": _fingerprint_normalize(self.title),
            "employment_type": _fingerprint_normalize(self.employment_type),
            "source_ats": self.source_ats,
            "description": hashlib.sha256(
                _fingerprint_normalize(self.description_text).encode("utf-8")
            ).hexdigest(),
        }
        blob = json.dumps(parts, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def row(self) -> dict[str, Any]:
        """Column values for the `postings` table (minus bookkeeping)."""
        d = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "raw"}
        d["locations"] = json.dumps(self.locations, ensure_ascii=False)
        d["countries"] = json.dumps(infer_countries(self.locations), ensure_ascii=False)
        d["work_auth"] = classify_work_auth(
            self.description_text or (html_to_text(self.description_html) if self.description_html else None))
        d["remote"] = None if self.remote is None else int(self.remote)
        low, high, currency = parse_compensation(self.compensation)
        d["comp_min"], d["comp_max"], d["comp_currency"] = low, high, currency
        # raw_json is kept only for forensics on postings that later close (a
        # closed posting can't be re-fetched). It re-embeds the description and
        # every normalized field, so it's ~12 KB/row uncompressed - zlib it.
        d["raw_json"] = (
            zlib.compress(json.dumps(self.raw, ensure_ascii=False).encode("utf-8"), 6)
            if self.raw
            else None
        )
        return d


def decode_raw(blob: bytes | str | None) -> dict[str, Any] | None:
    """Inverse of the raw_json packing in JobPosting.row()."""
    if not blob:
        return None
    if isinstance(blob, str):  # legacy uncompressed rows
        return json.loads(blob)
    return json.loads(zlib.decompress(blob).decode("utf-8"))
