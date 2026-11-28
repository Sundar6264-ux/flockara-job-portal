"""A sync lost to a reboot or crash is re-run by the hourly catch-up
(2026-09-30). Temporary database, the real chain replaced by recorders.

    ./venv/bin/python -m unittest job_portal.tests.test_catchup
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from job_portal import cli, config, db

LOG = logging.getLogger("test")


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Catchup(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = replace(config.load(), db_path=self.tmp / "t.db")
        db.init_db(self.cfg.db_path)
        self.conn = db.connect(self.cfg.db_path)
        self.calls = []
        self._orig = (cli.cmd_sync, cli.cmd_purge, cli.cmd_semantic_index)
        cli.cmd_sync = lambda *a: self.calls.append("sync") or 0
        cli.cmd_purge = lambda *a: self.calls.append("purge") or 0
        cli.cmd_semantic_index = lambda *a: self.calls.append("semantic") or 0

    def tearDown(self):
        cli.cmd_sync, cli.cmd_purge, cli.cmd_semantic_index = self._orig
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_row(self, started_h, finished=True, boards=5000, kind="sync", ok=1):
        self.conn.execute("INSERT INTO runs (kind, started_at, finished_at, ok, boards_total) VALUES (?, ?, ?, ?, ?)",
                          (kind, _ago(started_h), _ago(started_h - 4) if finished else None, ok, boards))
        self.conn.commit()

    def test_a_normal_day_does_nothing(self):
        self.run_row(20)
        cli.cmd_catchup(None, self.cfg, self.conn, LOG)
        self.assertEqual(self.calls, [])

    def test_a_failed_but_finished_sync_is_not_rerun_every_hour(self):
        self.run_row(20, ok=0)
        cli.cmd_catchup(None, self.cfg, self.conn, LOG)
        self.assertEqual(self.calls, [])

    def test_a_sync_killed_by_a_reboot_is_closed_and_rerun(self):
        self.run_row(30)                              # yesterday's, finished
        self.run_row(14, finished=False, boards=0)    # today's, died mid run
        self.run_row(1, finished=False, boards=1)     # a refresh from the web page, still going
        cli.cmd_catchup(None, self.cfg, self.conn, LOG)
        self.assertEqual(self.calls, ["sync", "purge", "semantic"])
        open_rows = [r["boards_total"] for r in self.conn.execute("SELECT boards_total FROM runs WHERE finished_at IS NULL")]
        self.assertEqual(open_rows, [1])                 # only the live one is left open

    def test_a_single_board_debug_run_does_not_count_as_the_daily_sync(self):
        self.run_row(30)
        self.run_row(1, boards=1)
        cli.cmd_catchup(None, self.cfg, self.conn, LOG)
        self.assertEqual(self.calls[0], "sync")
