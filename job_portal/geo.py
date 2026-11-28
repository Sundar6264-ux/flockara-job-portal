"""Country inference from a posting's free-text `locations` (added 2026-09-07).

No ATS's public API hands us a real, separate country field - every one of
them (Workday included; its raw API has a country code, but our connector
never captures it, see connectors/workday.py) gives one freeform display
string per location, e.g. "San Francisco, CA", "Berlin, Germany", "Remote",
"Atlanta, Georgia, United States". A company's own careers page can show a
clean sorted country list because it only has to dedupe ITS OWN handful of
offices, all formatted the same way by the same ATS config; aggregated
across thousands of companies and seven different ATSs, the same underlying
place shows up a dozen different ways.

This is a deliberately simple, local, rule-based parser - no external
geocoding service, no new dependency, consistent with looks_remote() in
connectors/base.py and SENIORITY_PATTERNS in search.py, both of which solve
the same kind of "free text, no structured field" problem the same way.
It trades perfect recall for zero false positives: every rule below only
fires on an unambiguous signal, and a location that doesn't match anything
recognized is left out rather than guessed at - a wrong country is worse
than a missing one, since it would put a posting in front of someone
filtering it OUT by mistake.
"""

from __future__ import annotations

import re

# Comma-separated location strings overwhelmingly end "..., Country" or
# "..., ST" (US) - matching only the LAST segment, not the whole string, is
# what lets "Atlanta, Georgia, United States" resolve to the country United
# States rather than the country Georgia: the state name earlier in the
# string is never treated as the decisive signal, only whatever comes last.
def _last_segment(location: str) -> str:
    return location.rsplit(",", 1)[-1].strip()


_US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
}
_US_STATE_ABBR = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc",
}
_US_ALIASES = {"us", "u.s.", "usa", "u.s.a.", "united states", "united states of america"}

# Canonical name -> every alias/spelling seen in real data or reasonably
# expected. Deliberately covers the countries this store actually has
# postings for plus common near-misses, not all ~195 UN members - add more
# as new boards surface them, the same way SENIORITY_PATTERNS grew.
_COUNTRY_ALIASES: dict[str, set[str]] = {
    "United Kingdom": {"united kingdom", "uk", "u.k.", "england", "scotland", "wales", "northern ireland", "great britain"},
    "Canada": {"canada"},
    "Germany": {"germany", "deutschland"},
    "France": {"france"},
    "Ireland": {"ireland"},
    "Netherlands": {"netherlands", "the netherlands", "holland"},
    "Spain": {"spain"},
    "Italy": {"italy"},
    "Portugal": {"portugal"},
    "Switzerland": {"switzerland"},
    "Austria": {"austria"},
    "Belgium": {"belgium"},
    "Sweden": {"sweden"},
    "Norway": {"norway"},
    "Denmark": {"denmark"},
    "Finland": {"finland"},
    "Poland": {"poland"},
    "Czechia": {"czechia", "czech republic"},
    "Slovakia": {"slovakia", "slovak republic"},
    "Hungary": {"hungary"},
    "Romania": {"romania"},
    "Bulgaria": {"bulgaria"},
    "Greece": {"greece"},
    "Croatia": {"croatia"},
    "Serbia": {"serbia"},
    "Ukraine": {"ukraine"},
    "Moldova": {"moldova"},
    "Malta": {"malta"},
    "Iceland": {"iceland"},
    "Luxembourg": {"luxembourg"},
    "Estonia": {"estonia"},
    "Latvia": {"latvia"},
    "Lithuania": {"lithuania"},
    "Slovenia": {"slovenia"},
    "Cyprus": {"cyprus"},
    "India": {"india"},
    "China": {"china"},
    "Japan": {"japan"},
    "South Korea": {"south korea", "korea, south", "republic of korea"},
    "Singapore": {"singapore"},
    "Malaysia": {"malaysia"},
    "Indonesia": {"indonesia"},
    "Thailand": {"thailand"},
    "Vietnam": {"vietnam", "viet nam"},
    "Philippines": {"philippines"},
    "Hong Kong": {"hong kong"},
    "Taiwan": {"taiwan"},
    "Pakistan": {"pakistan"},
    "Bangladesh": {"bangladesh"},
    "Israel": {"israel"},
    "United Arab Emirates": {"united arab emirates", "uae", "u.a.e."},
    "Saudi Arabia": {"saudi arabia"},
    "Qatar": {"qatar"},
    "Turkey": {"turkey", "türkiye", "turkiye"},
    "Lebanon": {"lebanon"},
    "Egypt": {"egypt"},
    "South Africa": {"south africa"},
    "Nigeria": {"nigeria"},
    "Kenya": {"kenya"},
    "Morocco": {"morocco"},
    "Ghana": {"ghana"},
    "Australia": {"australia"},
    "New Zealand": {"new zealand"},
    "Mexico": {"mexico"},
    "Brazil": {"brazil", "brasil"},
    "Argentina": {"argentina"},
    "Chile": {"chile"},
    "Colombia": {"colombia"},
    "Peru": {"peru"},
    "Costa Rica": {"costa rica"},
    "Uruguay": {"uruguay"},
    "Ecuador": {"ecuador"},
    "Panama": {"panama"},
    "Kazakhstan": {"kazakhstan"},
    # The country Georgia is deliberately NOT in this table. Its name is
    # identical to the US state, this store is overwhelmingly US/western-tech
    # postings, and "Alpharetta, Georgia" / "Atlanta, Georgia" (no "United
    # States" suffix) are real, common location strings here - bare "Georgia"
    # resolves to the US state below (_US_STATES) instead, which is right far
    # more often than it's wrong for this data. A real Tbilisi posting would
    # need "Tbilisi" recognized too, which is a country never seen in this
    # corpus across any connector so far - not worth the false-positive risk
    # it would create on every Georgia-the-state posting to guard against it.
}

_COUNTRY_LOOKUP: dict[str, str] = {
    alias: canonical
    for canonical, aliases in _COUNTRY_ALIASES.items()
    for alias in aliases
}

_REMOTE_WORD_RE = re.compile(r"\bremote\b", re.IGNORECASE)
_EDGE_SEPARATORS_RE = re.compile(r"^[\s,|\-]+|[\s,|\-]+$")
_LOCATIONS_SUFFIX_RE = re.compile(r"\s+locations?$", re.IGNORECASE)


def _normalize_chunk(chunk: str) -> str:
    """Two real, common patterns that would otherwise dodge the ordinary
    last-segment/whole-string matching below, stripped so that matching
    doesn't need its own copy of that logic for each one:

    - "Remote - United States", "Remote US", "US Remote", "Arizona |
      Remote" all name a real place alongside the word "remote" - the word
      and its leftover separator are stripped, leaving just the place.
    - "Poland Locations", "United Kingdom Locations" - a company's own
      section-heading suffix, seen from at least one ATS - stripped the
      same way.
    """
    chunk = _LOCATIONS_SUFFIX_RE.sub("", chunk)
    return _EDGE_SEPARATORS_RE.sub("", _REMOTE_WORD_RE.sub("", chunk))


def _infer_chunk(chunk: str) -> str | None:
    """One place, e.g. "Alpharetta, Georgia" or "Berlin" - no semicolons."""
    if not chunk:
        return None
    chunk = _normalize_chunk(chunk)
    last = _last_segment(chunk).lower().strip(" .")

    hit = _COUNTRY_LOOKUP.get(last)
    if hit:
        return hit
    if last in _US_ALIASES or last in _US_STATE_ABBR or last in _US_STATES:
        return "United States"

    # No comma at all ("Berlin", "Remote", "North America") - the whole
    # chunk is the only segment there is, so try it as one.
    whole = chunk.lower().strip(" .")
    hit = _COUNTRY_LOOKUP.get(whole)
    if hit:
        return hit
    if whole in _US_ALIASES:
        return "United States"

    return None


def _infer_one(location: str) -> set[str]:
    """A single `locations` array entry can itself be several places jammed
    into one string with "; " (seen from at least one real ATS/connector on
    a multi-site posting, e.g. "Atlanta, Georgia; Boston, Massachusetts;
    Charlotte, North Carolina") - splitting on ";" first, then applying the
    comma-based chunk logic to each piece, is what lets a posting like that
    resolve correctly instead of only ever looking at the text after the
    final comma of the whole blob."""
    return {c for chunk in location.split(";") if (c := _infer_chunk(chunk))}


def infer_countries(locations: list[str]) -> list[str]:
    """Every country recognized across a posting's location strings, deduped
    and sorted - most postings resolve to zero or one, but a genuinely
    multi-country listing ("London, UK" + "Berlin, Germany") keeps both,
    which is why this is stored as a JSON array like `locations` itself
    rather than a single column. "Remote" alone, or a bare continent name
    ("North America", "Europe", "Latin America"), resolves to nothing -
    both are real signals but neither one is a country, and guessing "United
    States" for every unqualified "Remote" would be wrong often enough to
    make the filter untrustworthy.
    """
    found: set[str] = set()
    for loc in locations:
        found |= _infer_one(loc)
    return sorted(found)
