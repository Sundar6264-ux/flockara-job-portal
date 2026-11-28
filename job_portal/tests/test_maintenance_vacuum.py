"""Tests for maintenance's VACUUM guard and the WAL size limit. Stdlib unittest,
real temp SQLite database.

    ./venv/bin/python -m unittest job_portal.tests.test_maintenance_vacuum

Real bug (2026-10-18, live): the weekly VACUUM ran out of disk on a 28 GB
database, crashed with "database or disk is full", and left a 27 GB WAL that
nothing ever shrank.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from job_portal import cli, db

_Usage = namedtuple("_Usage", "total used free")


class _FailingVacuum:
    """A connection whose VACUUM fails like a full disk; everything else passes through."""

    def __init__(self, conn):
        self.conn = conn
        self.statements = []

    def execute(self, sql, *a):
        self.statements.append(sql)
        if sql == "VACUUM":
            raise sqlite3.OperationalError("database or disk is full")
        return self.conn.execute(sql, *a)

    def commit(self):
        self.conn.commit()


class VacuumGuard(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.log = logging.getLogger("test-vacuum")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_skips_when_the_disk_cannot_hold_two_copies(self):
        size = 10 * 1024 ** 3
        with mock.patch("shutil.disk_usage", return_value=_Usage(0, 0, size)), \
             self.assertLogs("test-vacuum", "WARNING") as logs:
            after, rc = cli._vacuum_if_room(self.conn, self.db_path, size, self.log)
        self.assertEqual((after, rc), (size, 0))
        self.assertIn("VACUUM skipped", logs.output[0])

    def test_runs_and_truncates_the_wal_when_there_is_room(self):
        self.conn.execute("CREATE TABLE t (x TEXT)")
        self.conn.executemany("INSERT INTO t VALUES (?)", [("x" * 1000,)] * 2000)
        self.conn.commit()
        self.conn.execute("DELETE FROM t")
        self.conn.commit()
        size = self.db_path.stat().st_size
        after, rc = cli._vacuum_if_room(self.conn, self.db_path, size, self.log)
        self.assertEqual(rc, 0)
        self.assertLess(after, size)
        wal = Path(str(self.db_path) + "-wal")
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)

    def test_a_failed_vacuum_is_reported_and_the_wal_still_truncated(self):
        wrapped = _FailingVacuum(self.conn)
        size = self.db_path.stat().st_size
        with self.assertLogs("test-vacuum", "ERROR") as logs:
            _after, rc = cli._vacuum_if_room(wrapped, self.db_path, size, self.log)
        self.assertEqual(rc, 1)
        self.assertIn("database or disk is full", logs.output[0])
        self.assertIn("PRAGMA wal_checkpoint(TRUNCATE)", wrapped.statements)

    def test_connections_cap_the_wal_size(self):
        limit = self.conn.execute("PRAGMA journal_size_limit").fetchone()[0]
        self.assertEqual(limit, db.WAL_SIZE_LIMIT)


if __name__ == "__main__":
    unittest.main()
