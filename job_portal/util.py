"""Small shared helpers: UTC timestamps, HTML-to-text, logging setup."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path


def utcnow() -> str:
    """ISO-8601 UTC, second precision, always with a trailing Z."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def iso_age_days(value: str | None) -> int | None:
    """Age in days of an ISO-8601 timestamp, or None if absent/unparseable.

    Returns None rather than a number for a missing date on purpose: callers
    filtering by age must not treat "we don't know when this was posted" as
    "this is ancient" and silently drop it.
    """
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).days


def iso_age_hours(value: str | None) -> float | None:
    """Age in hours of an ISO-8601 timestamp, or None if absent/unparseable.
    Same missing-is-not-ancient contract as iso_age_days, one decimal of
    precision - health checks care about a run being 6 hours stuck, not 0 days."""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - stamp).total_seconds() / 3600, 1)


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        joined = "".join(self._parts)
        joined = re.sub(r"[ \t]+", " ", joined)
        joined = re.sub(r"\n\s*\n\s*\n+", "\n\n", joined)
        return joined.strip()


def html_to_text(html: str | None) -> str | None:
    if not html:
        return None
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()   # flushes buffered text; without it a trailing run is lost
    except Exception:
        return re.sub(r"<[^>]+>", " ", html).strip() or None
    return parser.text() or None


def setup_logging(level: str, log_file: Path, console: bool = True) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("job_portal")
    logger.setLevel(level)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
    fh = logging.FileHandler(log_file)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if console:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


# Board tokens stand in for a company name when the ATS sends none (Ashby, Lever
# and Workday tenants mostly do not). Title-casing the token alone gave names like
# "Runway Ml", "Bjakcareer" and "Weekday 1", which then travelled into Tailorbird's
# tracker and PDF names (owner report, 2026-09-30). A real name from the ATS is
# always used as is; this only improves the fallback.
_ACRONYMS = {"ai", "ml", "hq", "io", "api", "ux", "ui", "vr", "ar", "xr", "hr", "crm", "b2b", "qa", "bi", "ev",
             "3d", "nyc", "sf", "iq", "llm", "saas"}
_HIRING_SUFFIX = re.compile(r"(?:careers?|jobs|hiring|recruit(?:ing|ment)?|talent)$")


def company_from_token(token: str | None) -> str:
    """A readable company name from a board token: 'runway-ml' -> 'Runway ML',
    'bjakcareer' -> 'Bjak', 'weekday-1' -> 'Weekday', 'acme-careers' -> 'Acme'."""
    from urllib.parse import unquote
    words = [w for w in re.split(r"[-_\s.]+", unquote(token or "").strip().lower()) if w]
    while len(words) > 1 and (words[-1].isdigit() or _HIRING_SUFFIX.fullmatch(words[-1])):
        words.pop()
    if len(words) == 1:
        stem = _HIRING_SUFFIX.sub("", words[0])
        if len(stem) >= 3 and stem != words[0]:
            words = [stem]
    if not words:
        return (token or "").strip()
    return " ".join(w.upper() if w in _ACRONYMS else _cap(w) for w in words)


def _cap(word: str) -> str:
    """'360learning' -> '360Learning', '2ndwave' -> '2ndwave', 'acme' -> 'Acme'."""
    m = re.match(r"(\d+)(st|nd|rd|th)?(.*)$", word)
    if not m:
        return word.capitalize()
    digits, ordinal, rest = m.groups()
    if ordinal:
        return digits + ordinal + rest
    return digits + rest.capitalize()


def legacy_token_name(token: str | None) -> str:
    """The name the old fallback produced, so existing rows can be recognised."""
    return (token or "").replace("-", " ").replace("_", " ").title()
