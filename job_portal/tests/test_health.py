"""Backend tests for job_portal.health's _check_sync and _check_fit_index.
Stdlib unittest, real temp SQLite database.

    ./venv/bin/python -m unittest discover -s job_portal/tests
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_portal import db, health
from job_portal.matching import persistence as fit_persistence


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class SyncHealth(unittest.TestCase):
    """Real bug (found 2026-09-16, live): _check_sync required ok=1 (zero
    board failures across the whole sweep) to count a sync as successful,
    so a handful of permanently dead boards (a company renamed/removed its
    careers page - normal, ongoing background churn) kept the whole
    endpoint CRITICAL for 6 straight days even though a full sweep
    completed daily and ingested thousands of new postings each time.
    Real numbers from that week: 4-7 failed boards out of ~3,340 (0.1-0.2%
    failure rate)."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_run(self, *, kind="sync", finished_hours_ago=1.0, ok=True,
                     boards_total=3340, boards_failed=0, finished=True):
        started = _iso(finished_hours_ago + 2)
        finished = _iso(finished_hours_ago) if finished else None
        self.conn.execute(
            "INSERT INTO runs (kind, started_at, finished_at, ok, boards_total,"
            " boards_ok, boards_failed, postings_open) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, started, finished, int(ok), boards_total,
             boards_total - boards_failed, boards_failed, 0),
        )
        self.conn.commit()

    def test_a_full_sweep_with_a_handful_of_dead_boards_is_still_healthy(self):
        # The exact real-world scenario that used to report CRITICAL.
        self._insert_run(finished_hours_ago=1.0, ok=False, boards_total=3340, boards_failed=6)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.HEALTHY)

    def test_no_sync_run_at_all_is_critical(self):
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.CRITICAL)
        self.assertEqual(result["detail"], "no full sync sweep on record")

    def test_a_single_board_debug_run_does_not_count_as_a_fresh_sweep(self):
        # Only a targeted 1-board retry exists - the pipeline has NOT swept
        # recently even though a run technically finished cleanly.
        self._insert_run(finished_hours_ago=0.1, ok=True, boards_total=1, boards_failed=0)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.CRITICAL)

    def test_a_single_board_debug_run_does_not_mask_a_real_stale_sweep(self):
        self._insert_run(finished_hours_ago=60, ok=False, boards_total=3340, boards_failed=3)
        self._insert_run(finished_hours_ago=0.1, ok=True, boards_total=1, boards_failed=0)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.CRITICAL)
        self.assertAlmostEqual(result["age_hours"], 60, delta=0.1)

    def test_a_stale_but_not_critical_sweep_is_degraded(self):
        self._insert_run(finished_hours_ago=health.SYNC_STALE_H + 1, ok=True, boards_total=3340)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.DEGRADED)

    def test_a_very_stale_sweep_is_critical(self):
        self._insert_run(finished_hours_ago=health.SYNC_CRITICAL_H + 1, ok=True, boards_total=3340)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.CRITICAL)

    def test_a_recent_clean_sweep_is_healthy(self):
        self._insert_run(finished_hours_ago=1.0, ok=True, boards_total=3340, boards_failed=0)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.HEALTHY)

    def test_an_unfinished_run_is_not_counted(self):
        self._insert_run(finished_hours_ago=1.0, ok=True, boards_total=3340, finished=False)
        result = health._check_sync(self.conn)
        self.assertEqual(result["status"], health.CRITICAL)
        self.assertEqual(result["detail"], "no full sync sweep on record")


class FitIndexStuckDetection(unittest.TestCase):
    """Real bug (found 2026-09-16): the stuck-operation detector checked
    for status 'running', but persistence.py never writes that value -
    the real in-progress status is 'assessing' (see claim_next()). This
    string has been wrong since the check was introduced, so the one
    failure mode it exists for (a worker dying mid-assessment) was
    silently unmonitored - only a stale 'queued' row was ever caught."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        fit_persistence.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _enqueue_stuck(self, status: str, hours_ago: float):
        op_id = fit_persistence.enqueue_operation(
            self.conn, owner_slug="qa", resume_version="v1", resume_text="Backend engineer.",
            resume_addendum="", posting_id=1, posting_content_hash="h1", posting_title="Role",
            posting_company="Acme", assessor="rule", policy_version="p1", schema_version="s1",
            rule_version="r1",
        )
        self.conn.execute(
            "UPDATE fit_operations SET status = ?, created_at = ? WHERE id = ?",
            (status, _iso(hours_ago), op_id),
        )
        self.conn.commit()

    def test_a_stuck_assessing_row_is_detected(self):
        self._enqueue_stuck("assessing", health.FIT_OP_STUCK_H + 1)
        result = health._check_fit_index(self.conn)
        self.assertEqual(result["status"], health.DEGRADED)
        self.assertEqual(result["stuck_operations"], 1)

    def test_a_stuck_queued_row_is_still_detected(self):
        self._enqueue_stuck("queued", health.FIT_OP_STUCK_H + 1)
        result = health._check_fit_index(self.conn)
        self.assertEqual(result["status"], health.DEGRADED)

    def test_a_fresh_assessing_row_is_not_stuck(self):
        self._enqueue_stuck("assessing", 0.01)
        result = health._check_fit_index(self.conn)
        self.assertEqual(result["status"], health.HEALTHY)
        self.assertEqual(result["stuck_operations"], 0)

    def test_a_stuck_completed_row_is_not_flagged(self):
        self._enqueue_stuck("completed", health.FIT_OP_STUCK_H + 1)
        result = health._check_fit_index(self.conn)
        self.assertEqual(result["stuck_operations"], 0)


if __name__ == "__main__":
    unittest.main()


class LastRunAndGrowth(unittest.TestCase):
    """2026-09-26: a sync whose only failures are 404 boards read DEGRADED every
    day, and a 66% rise in open postings printed as "-64.8%"."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        db.init_db(self.tmpdir / "t.db")
        self.conn = db.connect(self.tmpdir / "t.db")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run_row(self, errors, kind="sync", ok=0, open_=100, hours=1.0):
        import json
        self.conn.execute(
            "INSERT INTO runs (kind, started_at, finished_at, ok, boards_total, boards_ok, boards_failed, notes, postings_open)"
            " VALUES (?, ?, ?, ?, 3340, 3330, 10, ?, ?)",
            (kind, _iso(hours + 1), _iso(hours), ok, json.dumps({"errors": errors}), open_))
        self.conn.commit()

    def test_only_gone_boards_is_healthy(self):
        self.run_row([{"board": "lever:x", "error": "NotFound('GET https://api.lever.co/v0/postings/x: HTTP 404')"},
                      {"board": "ashby:y", "error": "NotFound('... HTTP 404')"},
                      {"empty_boards_not_closed": ["icims:z"]}])
        r = health._check_last_run(self.conn)
        self.assertEqual(r["status"], health.HEALTHY, r)
        self.assertIn("2 board(s) no longer exist", r["detail"])

    def test_any_other_error_is_still_degraded(self):
        self.run_row([{"board": "lever:x", "error": "NotFound('HTTP 404')"},
                      {"board": "workday:a.wd1:S", "error": "FetchError('HTTP 500')"}])
        self.assertEqual(health._check_last_run(self.conn)["status"], health.DEGRADED)

    def test_a_failed_discover_is_still_degraded(self):
        self.run_row([], kind="discover")
        self.assertEqual(health._check_last_run(self.conn)["status"], health.DEGRADED)

    def test_growth_prints_as_a_rise_and_a_fall_as_a_fall(self):
        self.run_row([], ok=1, open_=2, hours=5)                 # baseline: 2 open
        for i in range(3):
            self.conn.execute("INSERT INTO postings (source_ats, board_token, external_id, title, status, content_hash,"
                              " first_seen_at, last_seen_at) VALUES ('greenhouse','a',?,'X','open','h','x','x')", (str(i),))
        self.conn.commit()
        r = health._check_open_postings(self.conn)
        self.assertIn("3 open vs baseline 2 (+50.0%)", r["detail"])
        self.assertEqual(r["status"], health.HEALTHY)
        self.conn.execute("UPDATE postings SET status = 'closed' WHERE external_id IN ('1', '2')")
        self.conn.commit()
        self.assertIn("(-50.0%)", health._check_open_postings(self.conn)["detail"])
