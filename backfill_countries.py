"""One-time backfill for the `postings.countries` column (added 2026-09-07,
see job_portal/geo.py and docs/DEVELOPMENT.md's "Location is one field, not two").

New postings get `countries` for free - models.py's JobPosting.row() computes
it from `locations` on every sync - but the ~72K rows already in the store
before this column existed need it computed retroactively, once, from their
already-stored `locations`. Safe to re-run: it only ever overwrites
`countries` from the current geo.py logic, so re-running after a rule
improvement there just refreshes every row to match.
"""

from __future__ import annotations

import json
import sqlite3

from job_portal import config
from job_portal.geo import infer_countries

BATCH = 1000


def main() -> None:
    cfg = config.load()
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT id, locations FROM postings").fetchall()
        print(f"{len(rows)} postings to backfill")
        updates = []
        for row in rows:
            try:
                locs = json.loads(row["locations"]) if row["locations"] else []
            except (json.JSONDecodeError, TypeError):
                locs = []
            countries = json.dumps(infer_countries(locs), ensure_ascii=False)
            updates.append((countries, row["id"]))

        for i in range(0, len(updates), BATCH):
            chunk = updates[i : i + BATCH]
            conn.executemany("UPDATE postings SET countries = ? WHERE id = ?", chunk)
            conn.commit()
            print(f"  {min(i + BATCH, len(updates))}/{len(updates)}")
        print("done")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
