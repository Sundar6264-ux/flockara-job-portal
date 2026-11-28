"""Word aware keyword matching for search (added 2026-09-21).

Keywords used to be plain substring LIKEs, which was the biggest relevance gap
in search: "ai engineer" matched "maintain", "email" and "available", so it
returned every engineering role (9,195 in the US); "java" matched JavaScript;
and excluding "intern" (the placeholder's own example) silently dropped every
posting that mentions "internal" or "international".

Now a term has to start and end on a word boundary, with a few common endings
allowed so "engineer" still finds engineers and engineering and "intern" still
excludes internships. A "quoted phrase" matches those words in order, and OR
between terms accepts either. SQL LIKE stays in front as a cheap prefilter, so
the Python check below only runs on rows that already contain the letters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

_ENDINGS = r"(?:s|es|ing|ings|ed|er|ers|ment|ments|ship|ships)?"
_WORD_CHAR = "a-z0-9"


@dataclass(frozen=True)
class Term:
    text: str          # lowercased, as typed (a phrase keeps its spaces)
    phrase: bool       # typed in quotes: exact words in order, no endings

    @property
    def pattern(self) -> str:
        return term_pattern(self.text, self.phrase)

    @property
    def like(self) -> str:
        """The longest plain fragment, for the LIKE prefilter: it must appear in
        any text the full pattern matches, whatever the separators were."""
        parts = re.findall(r"[a-z0-9+#.]+", self.text) or [self.text]
        return max(parts, key=len).strip(".") or self.text


def term_pattern(text: str, phrase: bool) -> str:
    words = [w for w in re.split(r"[\s\-/]+", text.strip()) if w]
    if not words:
        return r"(?!x)x"
    body = r"[\s\-/]+".join(re.escape(w) for w in words)
    if not phrase:
        # "full-stack" also finds "full stack" and "fullstack".
        body = r"[\s\-/]?".join(re.escape(w) for w in words) + _ENDINGS
    return rf"(?<![{_WORD_CHAR}]){body}(?![{_WORD_CHAR}])"


def parse(query: str) -> list[list[Term]]:
    """AND of OR groups: 'python "machine learning" react OR vue' ->
    [[python], ["machine learning"], [react, vue]]. OR must be upper case (or
    a bare |), so the word "or" typed in lower case is still an ordinary term."""
    groups: list[list[Term]] = []
    join_next = False
    for phrase, word in re.findall(r'"([^"]*)"|(\S+)', query or ""):
        if word in ("OR", "|"):
            join_next = bool(groups)
            continue
        text = (phrase if phrase else word).strip().lower()
        if not text:
            continue
        term = Term(text, bool(phrase))
        if join_next:
            groups[-1].append(term)
        else:
            groups.append([term])
        join_next = False
    return groups


# Words that mean the same thing (equivalents.py, owner request 2026-09-26: "a job
# that describes your skills in different words can be missed"). A typed word
# also finds its equivalents; a "quoted phrase" stays exact.
def _equiv() -> dict[str, tuple[str, ...]]:
    from .equivalents import search_index
    return search_index()


def expand(groups: list[list[Term]]) -> list[list[Term]]:
    """Each unquoted term also accepts its equivalents, inside its own OR group,
    so "backend engineer" finds "Back-end Developer" but still needs both ideas.
    A typed "machine learning" (two unquoted words) is two groups; the pair is
    also recognised and widened to "ml"."""
    out: list[list[Term]] = []
    for group in groups:
        grown = list(group)
        for term in group:
            if term.phrase:
                continue
            for alt in _equiv().get(term.text, ()):
                cand = Term(alt, False)
                if cand not in grown:
                    grown.append(cand)
        out.append(grown)
    # adjacent single words that together name a known term: machine + learning
    i = 0
    merged: list[list[Term]] = []
    while i < len(out):
        if (i + 1 < len(out) and len(groups[i]) == 1 and len(groups[i + 1]) == 1
                and not groups[i][0].phrase and not groups[i + 1][0].phrase):
            pair = f"{groups[i][0].text} {groups[i + 1][0].text}"
            if pair in _equiv():
                merged.append([Term(pair, True)] + [Term(a, False) for a in _equiv()[pair]])
                i += 2
                continue
        merged.append(out[i])
        i += 1
    return merged


def terms(query: str) -> list[Term]:
    """Flat list, for exclusions (where OR has no meaning)."""
    return [t for group in parse(query) for t in group]


@lru_cache(maxsize=512)
def _compiled(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def wordhit(text: str | None, pattern: str) -> int:
    """SQLite function wordhit(text, pattern): 1 if the pattern matches."""
    if not text:
        return 0
    return 1 if _compiled(pattern).search(text) else 0


def register(conn) -> None:
    conn.create_function("wordhit", 2, wordhit, deterministic=True)


# --- FTS5 query building (fts.py) -----------------------------------------------------

_TOKEN = re.compile(r"[\w+#]+")  # the index tokenizer: unicode61 with + and # inside words
_SUFFIXES = ("s", "es", "ing", "ings", "ed", "er", "ers", "ment", "ments", "ship", "ships")


def _quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _variants(word: str) -> list[str]:
    """The word and its common endings, as whole tokens. Explicit rather than a
    prefix query, so java finds javas but never javascript."""
    if not word.isalpha() or len(word) < 2:
        return [word]                                   # c++, c#, 401k, x
    if len(word) <= 3:
        return [word, word + "s"]                       # ai, ml, sql, api: exact, or plural
    out = [word] + [word + s for s in _SUFFIXES]
    if word.endswith("e"):
        out += [word[:-1] + "ing", word + "r", word + "rs", word + "d"]   # manage: managing, manager
    if word.endswith("y") and len(word) > 2:
        out += [word[:-1] + "ies"]                                          # company: companies
    return list(dict.fromkeys(out))


def fts_term(term: Term) -> str | None:
    words = [w.lower() for w in _TOKEN.findall(term.text)]
    if not words:
        return None
    if term.phrase:
        return _quote(" ".join(words))
    if len(words) > 1:
        # full-stack typed as one word: "full stack" as a phrase, or "fullstack".
        return f'({_quote(" ".join(words))} OR {_quote("".join(words))})'
    if term.text.endswith("*"):
        return _quote(words[0]) + "*"
    return "(" + " OR ".join(_quote(v) for v in _variants(words[0])) + ")"


def fts_query(groups: list[list[Term]], columns: list[str] | None = None) -> str | None:
    """An FTS5 MATCH expression: every group must match, any term within one.
    None when nothing in the query is matchable (only punctuation)."""
    parts = []
    for group in groups:
        alternatives = [x for x in (fts_term(t) for t in group) if x]
        if alternatives:
            parts.append("(" + " OR ".join(alternatives) + ")")
    if not parts:
        return None
    expr = " AND ".join(parts)
    if columns:
        expr = "{" + " ".join(columns) + "} : (" + expr + ")"
    return expr
