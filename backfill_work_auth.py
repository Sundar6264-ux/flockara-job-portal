"""Backfill `postings.work_auth` (added 2026-09-21, see job_portal/workauth.py).

New and changed postings get the column at ingest (models.JobPosting.row), but a
posting whose content never changes is only touched by `last_seen_at` on each
sync, so the rows already in the store need it computed once from their stored
description. Safe to re-run: it only overwrites `work_auth` from the current
rules, so re-running after a rule change refreshes every row to match.

    ./venv/bin/python backfill_work_auth.py            # open postings (what search shows)
    ./venv/bin/python backfill_work_auth.py --all      # closed ones too
"""

from __future__ import annotations

import sqlite3
import sys
import time

from job_portal import config, db
from job_portal.util import html_to_text
from job_portal.workauth import classify

BATCH = 500


def main() -> None:
    cfg = config.load()
    conn = db.connect(cfg.db_path)
    db.migrate(conn)
    where = "" if "--all" in sys.argv else "WHERE status = 'open'"
    try:
        ids = [r["id"] for r in conn.execute(f"SELECT id FROM postings {where} ORDER BY id")]
        print(f"{len(ids)} postings to classify")
        started, done, flagged = time.time(), 0, 0
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            q = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT id, description_text, description_html FROM postings WHERE id IN ({q})", chunk).fetchall()
            updates = []
            for r in rows:
                text = r["description_text"] or (html_to_text(r["description_html"]) if r["description_html"] else None)
                value = classify(text)
                flagged += bool(value)
                updates.append((value, r["id"]))
            # Short write transactions, so a sync or the web app is never blocked for long.
            conn.executemany("UPDATE postings SET work_auth = ? WHERE id = ?", updates)
            conn.commit()
            done += len(chunk)
            if done % 10000 < BATCH:
                print(f"  {done}/{len(ids)}  {time.time() - started:.0f}s")
        print(f"done: {done} classified, {flagged} with at least one signal, {time.time() - started:.0f}s")
    except sqlite3.Error as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
