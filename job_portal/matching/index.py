"""Build and refresh the local FTS5 retrieval index from the live `postings`
table.

`postings` is read only - a plain `SELECT` over open rows. The searchable copy
lives in `fit_posting_snapshot` (+ its FTS5 shadow), so retrieval never holds a
lock on the table sync writes to, and a change to ingestion can never be caused
from here. `refresh()` is idempotent: it upserts changed rows, drops rows no
longer open, and records nothing back into `postings`.

A posting whose `content_hash` moved since it was last indexed also marks any
*completed* assessment operation for that posting `stale`, so a result is never
shown against a description that has since changed under it.
"""

from __future__ import annotations

import sqlite3

from ..util import utcnow
from . import persistence

# Full rows (with descriptions) are read and tokenised in bounded batches so the
# worker thread stays responsive and memory stays flat.
_BATCH = 500

# Pass one reads only ids and hashes. The open corpus outgrew the original
# single fetchall() of full rows: 783k open postings carry 3.9 GB of description
# text, the web process holding them all reached 6.1 GB and the kernel killed it
# on 2026-10-14 (box has 6.9 GB). Only a few thousand rows change per sync, so
# pass two fetches full rows for just those, _BATCH ids at a time.
_OPEN = "status = 'open' AND COALESCE(description_text, '') <> ''"

_HASHES_SQL = f"SELECT id, content_hash FROM postings WHERE {_OPEN}"

_ROWS_SQL = """
    SELECT id, title, company_name, description_text, locations, workplace_type,
           employment_type, apply_url, canonical_url, posted_at, source_ats, content_hash
    FROM postings
    WHERE id IN ({ids}) AND """ + _OPEN


def refresh(index_conn: sqlite3.Connection, source_conn: sqlite3.Connection,
           *, log=None, progress=None) -> dict:
    """index_conn and source_conn may be the same connection (one SQLite file).
    They are separate parameters so a caller can pass a read-only source handle
    if it wants belt-and-braces isolation."""
    persistence.init_schema(index_conn)
    existing = persistence.snapshot_hashes(index_conn)
    seen: set[int] = set()
    added = updated = unchanged = restaled = 0

    changed: list[int] = []
    for pid, digest in source_conn.execute(_HASHES_SQL):
        pid = int(pid)
        seen.add(pid)
        if existing.get(pid) == digest:
            unchanged += 1
        else:
            changed.append(pid)
    total = len(seen)

    for start in range(0, len(changed), _BATCH):
        ids = changed[start:start + _BATCH]
        rows = source_conn.execute(_ROWS_SQL.format(ids=",".join("?" * len(ids))), ids).fetchall()
        seen.difference_update(set(ids) - {int(r["id"]) for r in rows})   # closed between the passes
        for row in rows:
            pid = int(row["id"])
            digest = row["content_hash"]
            title = row["title"] or "Untitled role"
            persistence.snapshot_upsert(index_conn, {
                "posting_id": pid,
                "content_hash": digest,
                "title": title,
                "company_name": row["company_name"],
                "locations": row["locations"],
                "workplace_type": row["workplace_type"],
                "employment_type": row["employment_type"],
                "apply_url": row["apply_url"],
                "canonical_url": row["canonical_url"],
                "posted_at": row["posted_at"],
                "source_ats": row["source_ats"],
                "indexed_at": utcnow(),
            })
            persistence.fts_upsert(index_conn, pid, title, row["company_name"], row["description_text"] or "")
            if pid in existing:
                updated += 1
                restaled += persistence.mark_stale_for_posting(index_conn, pid, digest)
            else:
                added += 1
        index_conn.commit()
        if progress:
            progress(unchanged + min(start + _BATCH, len(changed)), total)

    stale_ids = [pid for pid in existing if pid not in seen]
    persistence.snapshot_delete(index_conn, stale_ids)
    index_conn.commit()

    persistence.meta_set(index_conn, "last_build", utcnow())
    persistence.meta_set(index_conn, "last_source_open", str(total))
    index_conn.commit()

    stats = {
        "source_open_postings": total,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "removed": len(stale_ids),
        "operations_restaled": restaled,
    }
    if log:
        log.info("fit index refresh: %s", stats)
    return stats
