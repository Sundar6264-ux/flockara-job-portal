"""Words and phrases that mean the same thing in a job posting (2026-09-26).

One table, two users:

* search (textmatch.expand): a typed word also finds its equivalents, so
  "backend engineer" finds "Back-end Developer" and "k8s" finds Kubernetes.
* resume scoring (search.term_counts): both the resume and every posting are
  rewritten to one canonical form before counting terms, so a posting that says
  "server-side" and a resume that says "backend" share a term instead of scoring
  as unrelated.

Built from the fit engine's skill vocabulary (matching.normalize._SKILL_VARIANTS,
the same table the fit engine trusts for evidence) plus a short list of role
words. Variants that are ordinary English words are left out on purpose: "go",
"shell", "rest", "spring", "express" and friends would otherwise make "golang"
match every posting that says "go".
"""

from __future__ import annotations

import re
from functools import lru_cache

from .matching.normalize import _SKILL_VARIANTS

# Variants that are also common words, or too ambiguous to widen a search with.
_UNSAFE = {
    "go", "py", "r", "r language", "r programming", "tf", "dl", "torch", "shell", "containers", "rest",
    "spring", "express", "node", "oracle", "dynamo", "cv (vision)", "unix", "github", "gitlab", "bitbucket",
    "ror", "elk", "swift", "ruby", "rust", "scala", "git", "linux", "agile", "scrum", "excel", "jira",
    "helm", "flask", "dbt", "es6", "es2015", "psql", "ci cd",
}

# Role and area words the skill table does not cover. Each tuple is one meaning;
# the first entry is the canonical form used for scoring.
_ROLE_GROUPS: list[tuple[str, ...]] = [
    ("backend", "back end", "back-end", "server side", "server-side"),
    ("frontend", "front end", "front-end"),
    ("fullstack", "full stack", "full-stack"),
    ("sre", "site reliability"),
    ("devops", "dev ops"),
    ("infosec", "information security", "cybersecurity", "cyber security"),
    ("qa", "quality assurance"),
    ("ux", "user experience"),
    ("ui", "user interface"),
    ("etl", "data pipeline", "data pipelines"),
    ("rn", "registered nurse"),
    ("cpa", "certified public accountant"),
    ("hr", "human resources"),
    ("tpm", "technical program manager"),
]

# Search only: job title words. Not used for scoring, where "engineer" is a
# stopword already and folding developer into it would drop the word.
_SEARCH_ONLY: list[tuple[str, ...]] = [
    ("engineer", "developer", "programmer"),
    ("swe", "software engineer"),
    ("sde", "software development engineer", "software engineer"),
    ("pm", "product manager"),
]


def _key(canonical: str) -> str:
    """One token the scorer's tokenizer keeps whole: "machine learning" ->
    "machinelearning", "node.js" stays "node.js", "c++" stays "c++"."""
    return re.sub(r"[^a-z0-9+#.]", "", canonical.lower())


@lru_cache(maxsize=1)
def groups() -> list[tuple[str, ...]]:
    """Every equivalence group, canonical form first, unsafe variants removed."""
    out: list[tuple[str, ...]] = []
    for canonical, variants in _SKILL_VARIANTS.items():
        # An unsafe canonical ("go") is dropped too; the group keeps its safe
        # spellings ("golang"), the first of which becomes its scoring form.
        members = [m for m in dict.fromkeys((canonical, *variants)) if m not in _UNSAFE]
        if len(members) > 1:
            out.append(tuple(members))
    out.extend(_ROLE_GROUPS)
    return out


@lru_cache(maxsize=1)
def search_index() -> dict[str, tuple[str, ...]]:
    """term -> the other terms that mean the same, for widening a search."""
    index: dict[str, list[str]] = {}
    for group in groups() + _SEARCH_ONLY:
        for w in group:
            bucket = index.setdefault(w, [])
            bucket.extend(x for x in group if x != w and x not in bucket)
    return {k: tuple(v) for k, v in index.items()}


@lru_cache(maxsize=1)
def _scoring_rules() -> tuple[re.Pattern | None, dict[str, str]]:
    """A phrase rewrite (multi word and punctuated variants, longest first) and a
    single token map, both to the group's canonical key."""
    phrases: dict[str, str] = {}
    tokens: dict[str, str] = {}
    for group in groups():
        key = _key(group[0])
        for variant in group:
            v = variant.lower()
            if re.fullmatch(r"[a-z0-9][a-z0-9+#.]*", v):
                if v != key:
                    tokens[v] = key
            else:
                phrases[v] = key
    if not phrases:
        return None, tokens
    alternation = "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True))
    pattern = re.compile(rf"(?<![a-z0-9])(?:{alternation})(?![a-z0-9])", re.IGNORECASE)
    rewrite = {p: phrases[p] for p in phrases}
    _scoring_rules.rewrite = rewrite  # type: ignore[attr-defined]
    return pattern, tokens


def canonical_text(text: str) -> str:
    """Rewrite multi word variants to their canonical key, for the scorer."""
    pattern, _tokens = _scoring_rules()
    if not text or pattern is None:
        return text
    rewrite = _scoring_rules.rewrite  # type: ignore[attr-defined]
    return pattern.sub(lambda m: " " + rewrite[m.group(0).lower()] + " ", text)


def canonical_token(token: str) -> str:
    return _scoring_rules()[1].get(token, token)
