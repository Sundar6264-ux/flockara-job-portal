"""Similar job titles by meaning (added 2026-09-26).

Keyword search only finds a posting that uses the words you typed, even with
textmatch's equivalents. "cloud security" found 15 titles; a posting called
"Cloud Infrastructure Engineer" or "Security Engineer, Cloud Platform" could
only turn up by accident. This module adds postings whose TITLE means nearly
the same as the typed words, using a small local sentence model
(all-MiniLM-L6-v2, 384 numbers per title, Apache 2.0). No API, no cost per
search, and nothing leaves the machine.

It only ever ADDS candidates: every filter (country, date, remote, work
authorization, exclusions) still applies to them, the resume score and the fit
engine still rank them, and the page labels each one "Similar title" so it is
clear why it is there.

Optional in every way: without `fastembed` installed, without a built index, or
with JOBPORTAL_SEMANTIC=off, search is exactly keyword search, as before.

Titles, not whole postings: one vector per distinct title (about half as many
as postings, since a role is reposted per city), cheap to build (about 300 a
second on three cores) and small enough to hold in memory. Whole resumes and
whole descriptions were tried first and matched poorly: the model reads only
its first 256 tokens, which for a resume is mostly contact details.

    python -m job_portal semantic-index     # new titles only; run after sync
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("job_portal.semantic")

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DIM = 384
_THREADS = 3

_lock = threading.Lock()
_model = None
_model_failed = False
_matrix = None            # (keys, float32 matrix), normalised rows
_loaded_at = 0.0
_RELOAD_SECONDS = 1800


def enabled() -> bool:
    return os.environ.get("JOBPORTAL_SEMANTIC", "on").strip().lower() not in ("off", "0", "false", "no")


def _cache_dir() -> str:
    # Inside the app's own data directory, so a reboot (which clears /tmp) does
    # not mean downloading the model again.
    root = Path(os.environ.get("JOBPORTAL_DB", "data/job_portal.db")).resolve().parent
    path = root / "models"
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _get_model():
    global _model, _model_failed
    if _model is not None or _model_failed:
        return _model
    with _lock:
        if _model is None and not _model_failed:
            try:
                from fastembed import TextEmbedding
                _model = TextEmbedding(MODEL, threads=_THREADS, cache_dir=_cache_dir())
            except Exception:  # noqa: BLE001 - not installed, offline first run, anything: keyword search carries on
                log.warning("similar titles unavailable: the sentence model could not load", exc_info=True)
                _model_failed = True
    return _model


def available() -> bool:
    if not enabled():
        return False
    try:
        import numpy  # noqa: F401
        import fastembed  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS title_vec (title_key TEXT PRIMARY KEY, model TEXT NOT NULL, vec BLOB NOT NULL)")


def build(conn: sqlite3.Connection, *, batch: int = 512, limit: int | None = None) -> dict:
    """Embed every distinct open title that has no vector yet. Titles are keyed
    exactly as SQL computes lower(trim(title)), so the search clause can match
    them back without Python and SQL disagreeing about case."""
    import numpy as np
    ensure_table(conn)
    model = _get_model()
    if model is None:
        return {"embedded": 0, "error": "model unavailable"}
    todo = [r[0] for r in conn.execute(
        "SELECT DISTINCT lower(trim(title)) AS k FROM postings WHERE status = 'open' AND title IS NOT NULL "
        "AND trim(title) <> '' AND lower(trim(title)) NOT IN (SELECT title_key FROM title_vec WHERE model = ?)",
        (MODEL,))]
    if limit:
        todo = todo[:limit]
    t0 = time.time()
    done = 0
    for i in range(0, len(todo), batch):
        keys = todo[i:i + batch]
        vecs = np.asarray(list(model.embed(keys, batch_size=128)), dtype=np.float32)
        vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
        with conn:
            conn.executemany("INSERT OR REPLACE INTO title_vec (title_key, model, vec) VALUES (?, ?, ?)",
                             [(k, MODEL, v.astype(np.float16).tobytes()) for k, v in zip(keys, vecs)])
        done += len(keys)
    return {"embedded": done, "seconds": round(time.time() - t0, 1),
            "total": conn.execute("SELECT COUNT(*) FROM title_vec WHERE model = ?", (MODEL,)).fetchone()[0]}


def prune(conn: sqlite3.Connection) -> int:
    """Drop vectors for titles no open posting uses any more (weekly is plenty)."""
    ensure_table(conn)
    with conn:
        cur = conn.execute("DELETE FROM title_vec WHERE title_key NOT IN "
                           "(SELECT DISTINCT lower(trim(title)) FROM postings WHERE status = 'open' AND title IS NOT NULL)")
    return cur.rowcount


_checked_at = 0.0
_CHECK_SECONDS = 60


def _load(conn: sqlite3.Connection):
    """The title matrix, reloaded when the index has grown or shrunk (checked at
    most once a minute, one COUNT) or every half hour regardless, so the daily
    semantic-index run shows up without restarting the web server."""
    global _matrix, _loaded_at, _checked_at
    now = time.time()
    if _matrix is not None and now - _loaded_at < _RELOAD_SECONDS:
        if now - _checked_at < _CHECK_SECONDS:
            return _matrix
        _checked_at = now
        try:
            count = conn.execute("SELECT COUNT(*) FROM title_vec WHERE model = ?", (MODEL,)).fetchone()[0]
        except sqlite3.OperationalError:
            count = -1
        if count == len(_matrix[0]):
            return _matrix
    import numpy as np
    try:
        rows = conn.execute("SELECT title_key, vec FROM title_vec WHERE model = ?", (MODEL,)).fetchall()
    except sqlite3.OperationalError:
        rows = []                                     # never built
    if not rows:
        _matrix, _loaded_at = None, now
        return None
    keys = [r[0] for r in rows]
    # float16 on disk, float32 in memory (about 70 MB for 45,000 titles), so a
    # search is one matrix product with no per query copy.
    mat = np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float16).reshape(len(rows), DIM).astype(np.float32)
    _matrix, _loaded_at = (keys, mat), now
    return _matrix


def similar_titles(conn: sqlite3.Connection, query: str, *, floor: float | None = None,
                   max_titles: int | None = None) -> list[str]:
    """Title keys that mean nearly what `query` says, best first, above a fixed
    similarity floor (JOBPORTAL_SEMANTIC_MIN, default 0.65, measured on the live
    titles: "Backend Developer" is 0.80 from "backend engineer", "Cloud Engineer"
    0.60 from "cloud security", unrelated titles under 0.45). Empty when anything
    is unavailable."""
    if not query or not available():
        return []
    floor = float(os.environ.get("JOBPORTAL_SEMANTIC_MIN", "0.65")) if floor is None else floor
    max_titles = int(os.environ.get("JOBPORTAL_SEMANTIC_MAX_TITLES", "80")) if max_titles is None else max_titles
    try:
        import numpy as np
        loaded = _load(conn)
        model = _get_model()
        if loaded is None or model is None:
            return []
        keys, mat = loaded
        q = np.asarray(next(iter(model.query_embed(query))), dtype=np.float32)
        q /= max(float(np.linalg.norm(q)), 1e-9)
        sims = mat @ q
        order = np.argsort(-sims)[: max_titles * 3]
        out = []
        for i in order:
            if sims[i] < floor:
                break
            if _family_ok(query, keys[i], float(sims[i]), floor):
                out.append(keys[i])
                if len(out) >= max_titles:
                    break
        return out
    except Exception:  # noqa: BLE001 - an extra must never cost the person their search
        log.exception("similar titles failed")
        return []


# Family gate (2026-09-26): similarity alone let "Staff Frontend Engineer" in for
# "backend engineer" (0.78) and "Civil Engineer Intern" in for a software intern.
# The fit engine's own job family classifier decides how close a title must be.
SIBLING_MIN = 0.85        # another family in the same group (backend vs frontend)
UNKNOWN_MIN = 0.78        # a title the classifier does not recognise

# Words that say nothing about the kind of work, so sharing only these with the
# query is no evidence ("Campus Administrative Intern" for software engineer intern).
_GENERIC = {
    "engineer", "engineers", "engineering", "developer", "senior", "sr", "junior", "jr", "staff", "lead",
    "principal", "intern", "internship", "interns", "manager", "associate", "specialist", "analyst",
    "consultant", "officer", "director", "head", "of", "and", "the", "for", "to", "in", "i", "ii", "iii",
    "iv", "remote", "hybrid", "contract", "temporary", "part", "time", "full", "&", "-", "/",
}


def _words(text: str) -> set[str]:
    import re
    return {w for w in re.findall(r"[a-z0-9+#]+", text.lower()) if w not in _GENERIC and len(w) > 1}


def _family_ok(query: str, title: str, sim: float, floor: float) -> bool:
    """Same job family as the query: the normal floor. Anything else must also
    share a word that says what the work is, and clear a higher bar; a different
    profession altogether never gets in."""
    from .matching import families
    # A level typed in the query ("intern", "senior") is part of what was asked:
    # a title more than one level away is not similar, whatever the family.
    ql = families.job_level(query)
    if ql != "mid":
        gap = abs(families.LEVEL_RANK.get(families.job_level(title), 2) - families.LEVEL_RANK.get(ql, 2))
        if gap > 1:
            return False
    qf = families.family_of_title(query)
    tf = families.family_of_title(title)
    if qf != "other" and tf == qf:
        return sim >= floor
    shares = bool(_words(query) & _words(title))
    if qf == "other" or tf == "other":
        return shares and sim >= max(floor, UNKNOWN_MIN)
    if families.group(tf) == families.group(qf):
        return shares and sim >= max(floor, SIBLING_MIN)
    return False


def query_text(query: str) -> str:
    """What the model reads: the typed words without search syntax."""
    import re
    text = re.sub(r"\b(OR)\b|\|", " ", query or "")
    return " ".join(text.replace('"', " ").split())[:200]
