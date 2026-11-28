"""Backend tests for job_portal.matching.persistence's sync_completed_since -
the Fit index's only automatic refresh trigger. Stdlib unittest, real temp
SQLite database (needs both job_portal.db's own schema.sql for `runs` and
persistence.init_schema() for the fit_* tables).

    ./venv/bin/python -m unittest discover -s job_portal/matching/tests
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_portal import db
from job_portal.matching.persistence import sync_completed_since


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class SyncCompletedSince(unittest.TestCase):
    """Real bug (found 2026-09-16, live): this required ok=1 (zero board
    failures across the whole sweep) - the same unachievable bar
    health.py's _check_sync used to require. Because no ok=1 sweep had
    finished since 2026-09-07, this was permanently False for 9 days: the
    Fit index never auto-refreshed despite sync running daily. Confirmed
    against the live database: 36,406 currently-open postings (roughly
    half the open corpus) were never indexed, and 4,759 indexed snapshot
    rows pointed at postings that had since closed."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_sync(self, *, finished_hours_ago=1.0, ok=True, boards_total=3340, boards_failed=0):
        self.conn.execute(
            "INSERT INTO runs (kind, started_at, finished_at, ok, boards_total,"
            " boards_ok, boards_failed) VALUES ('sync', ?, ?, ?, ?, ?, ?)",
            (_iso(finished_hours_ago + 2), _iso(finished_hours_ago), int(ok),
             boards_total, boards_total - boards_failed, boards_failed),
        )
        self.conn.commit()

    def test_a_full_sweep_with_a_handful_of_dead_boards_still_triggers_a_refresh(self):
        # The exact real-world scenario that used to be permanently False.
        self._insert_sync(finished_hours_ago=1.0, ok=False, boards_total=3340, boards_failed=6)
        self.assertTrue(sync_completed_since(self.conn, None))
        self.assertTrue(sync_completed_since(self.conn, _iso(2.0)))
        self.assertFalse(sync_completed_since(self.conn, _iso(0.5)))

    def test_no_sync_at_all_never_triggers(self):
        self.assertFalse(sync_completed_since(self.conn, None))

    def test_a_single_board_debug_run_does_not_trigger_a_refresh(self):
        self._insert_sync(finished_hours_ago=0.1, ok=True, boards_total=1, boards_failed=0)
        self.assertFalse(sync_completed_since(self.conn, None))

    def test_a_single_board_debug_run_does_not_mask_a_real_earlier_sweep(self):
        self._insert_sync(finished_hours_ago=5.0, ok=True, boards_total=3340, boards_failed=0)
        self._insert_sync(finished_hours_ago=0.1, ok=True, boards_total=1, boards_failed=0)
        self.assertTrue(sync_completed_since(self.conn, _iso(6.0)))
        self.assertFalse(sync_completed_since(self.conn, _iso(4.0)))


if __name__ == "__main__":
    unittest.main()
