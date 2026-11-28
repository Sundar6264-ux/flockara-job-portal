"""One-time backfill for the `postings.dedupe_fingerprint` column (added
2026-09-11, see job_portal/models.py's JobPosting.dedupe_fingerprint and
job_portal/search.py's ranking-time dedup - the 2026-09-11 QA audit fix for
duplicate location/requisition variants dominating results).

New postings get it for free - store.py's upsert_posting computes it on
every sync - but the ~75K rows already in the store before this column
existed need it computed retroactively, once, from their already-stored
fields. Safe to re-run: it only ever overwrites dedupe_fingerprint from the
current models.py logic, so re-running after a fingerprint-rule change just
refreshes every row to match.
"""

from __future__ import annotations

import sqlite3

from job_portal import config
from job_portal.models import JobPosting

BATCH = 1000


def main() -> None:
    cfg = config.load()
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, source_ats, title, company_name, employment_type, description_text FROM postings"
        ).fetchall()
        print(f"{len(rows)} postings to backfill")
        updates = []
        for row in rows:
            posting = JobPosting(
                source_ats=row["source_ats"], board_token="", external_id="",
                title=row["title"], company_name=row["company_name"],
                employment_type=row["employment_type"], description_text=row["description_text"],
            )
            updates.append((posting.dedupe_fingerprint(), row["id"]))

        for i in range(0, len(updates), BATCH):
            chunk = updates[i : i + BATCH]
            conn.executemany("UPDATE postings SET dedupe_fingerprint = ? WHERE id = ?", chunk)
            conn.commit()
            print(f"  {min(i + BATCH, len(updates))}/{len(updates)}")
        print("done")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
