"""Small pure text helpers shared across the package: tokenising, sentence
splitting, whitespace normalisation, and content hashing.

Deliberately its own thing, not an import from `job_portal.search`. The
keyword search there is explicitly out of scope for this feature and must stay
untouched; coupling to its tokenizer would also drag its ~200-word stopword
list (tuned for a different job) in here. This stopword set is small on
purpose - it strips only grammar and the most generic job-ad connective
tissue, so that real signal ("kubernetes", "rust", "pmp") always survives.
"""

from __future__ import annotations

import functools
import hashlib
import re

# Grammar words plus the handful of job-ad framing words that carry no signal
# about fit ("experience", "requirements", "responsibilities"). Kept short:
# an over-eager stopword list is how a real required skill silently vanishes.
#
# `where`/`one`/`first`/`other`/`use`/`own` (and their obvious inflections)
# added 2026-09-11 after a live QA audit found `evidence_for()` in
# assessment.py treating these as legitimate discriminating requirement
# terms: an EEO/legal disclaimer extracted as its own requirement was marked
# `supported` via the shared token "where", and general-purpose programming
# experience was marked `supported` through the alternative token "one".
# None of these words are ever the load-bearing term in a real requirement,
# so removing them here - before either side of the comparison is even
# tokenized - closes the gap for every caller, not just the one path that
# happened to be audited. The audit's other examples ("states", "building",
# "record", "processing") are real English content words rather than pure
# grammar, so they go in assessment.py's own `_GENERIC` instead - see the
# comment there.
STOPWORDS = frozenset(
    """
    a an and are as at be by for from in is it of on or that the to with
    you your we our us this these those they them their he she his her
    will can could should would may might must have has had do does did
    not no nor but if then than so such into over under out up down off
    role roles job jobs position positions title titles
    experience experiences year years yrs
    required require requires requirement requirements
    preferred prefer preference qualification qualifications
    responsibility responsibilities responsible
    team teams work working works
    ability able strong excellent good great skill skills
    plus bonus etc ideal ideally including include includes
    where one first other use uses used using own owns owned
    """.split()
)

MIN_RESUME_CHARS = 40  # below this a resume is a fragment, not assessable

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#./-]*")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+|(?:\s[-•·*]\s)")
_WS_RE = re.compile(r"\s+")


def normalize_ws(text: str | None) -> str:
    """Collapse every run of whitespace to one space and strip. This is the
    canonical form a cited resume span is checked against, so the validator and
    the assessor can never disagree about what counts as 'present in the
    resume'."""
    return _WS_RE.sub(" ", (text or "").replace(" ", " ")).strip()


def tokens(text: str | None) -> list[str]:
    """Lowercase word tokens, keeping the inner punctuation that makes a skill
    name ('c++', 'ci/cd', 'node.js', '.net'). One- and two-letter tokens and
    bare numbers are dropped - they are almost never the load-bearing term in a
    requirement and they blow up false matches."""
    out: list[str] = []
    for match in _TOKEN_RE.finditer((text or "").lower()):
        token = match.group(0).strip("./-")
        if not token or token in STOPWORDS:
            continue
        if token.isdigit():
            continue
        if len(token) < 3 and token not in _SHORT_KEEP:
            continue
        out.append(token)
    return out


# Short tokens that are real, load-bearing skills and must survive the length
# filter above.
_SHORT_KEEP = frozenset({"go", "r", "c", "c#", "c++", "ml", "ai", "qa", "ux", "ui", "js", "aws", "gcp", "sql", "etl", "bi", "pm"})


def token_set(text: str | None) -> frozenset[str]:
    """Memoized (2026-09-21): the assessor asks for the same resume sentences'
    token sets once per requirement, which on a long real resume was about 60 ms
    a pair. Pure function of the string, so caching changes speed only. Frozen
    so no caller can mutate a shared cached set."""
    return _token_set_cached(text or "")


@functools.lru_cache(maxsize=65536)
def _token_set_cached(text: str) -> frozenset[str]:
    return frozenset(tokens(text))


def sentences(text: str | None) -> list[str]:
    return list(_sentences_cached(text or ""))


@functools.lru_cache(maxsize=256)
def _sentences_cached(text: str) -> tuple[str, ...]:
    return tuple(_split_sentences(text))


def _split_sentences(text: str | None) -> list[str]:
    """Split into candidate 'sentences' - real sentences, list items, and
    newline-separated lines. Used to pull the specific resume line that backs a
    requirement, rather than citing the whole document."""
    raw = _SENT_SPLIT_RE.split(text or "")
    return [normalize_ws(part) for part in raw if part and normalize_ws(part)]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resume_version(resume_text: str, addendum: str = "") -> str:
    """A stable id for exactly the text that gets assessed. Clarification
    answers are folded in as an addendum, so answering a question produces a
    genuinely new version (and a genuine cache miss) without ever mutating the
    candidate's original resume text."""
    canonical = normalize_ws(resume_text)
    if addendum.strip():
        canonical = canonical + "\n\n" + normalize_ws(addendum)
    return sha256_text(canonical)
