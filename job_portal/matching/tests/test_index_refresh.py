"""Backend tests for job_portal.matching.index.refresh. Stdlib unittest, real
temp SQLite database (job_portal.db's schema.sql for `postings`, plus
persistence.init_schema() for the fit_* tables).

    ./venv/bin/python -m unittest discover -s job_portal/matching/tests

Real bug (2026-10-14, live): refresh() read every open posting with its full
description in one fetchall(). At 783k open postings (3.9 GB of description
text) the web process that runs it reached 6.1 GB and the kernel killed it.
refresh() now reads ids and hashes first and full rows only for what changed;
these tests pin that the results are the same and that unchanged rows are
never read in full.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from job_portal import db
from job_portal.matching import index, persistence


class _Tracing:
    """A source connection that records every SQL statement run on it."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.statements: list[str] = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        return self.conn.execute(sql, params)


class Refresh(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        persistence.init_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _posting(self, pid, *, digest="h1", status="open", description="Python backend role"):
        self.conn.execute(
            "INSERT OR REPLACE INTO postings (id, source_ats, board_token, external_id, title, company_name,"
            " description_text, first_seen_at, last_seen_at, content_hash, status)"
            " VALUES (?, 'ashby', 'acme', ?, ?, 'Acme', ?, '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', ?, ?)",
            (pid, str(pid), f"Engineer {pid}", description, digest, status))
        self.conn.commit()

    def _indexed(self) -> dict[int, str]:
        return persistence.snapshot_hashes(self.conn)

    def test_first_build_indexes_every_open_posting(self):
        for pid in (1, 2, 3):
            self._posting(pid)
        self._posting(4, status="closed")
        self._posting(5, description="")
        stats = index.refresh(self.conn, self.conn)
        self.assertEqual(stats["source_open_postings"], 3)
        self.assertEqual((stats["added"], stats["updated"], stats["unchanged"], stats["removed"]), (3, 0, 0, 0))
        self.assertEqual(set(self._indexed()), {1, 2, 3})

    def test_second_refresh_updates_adds_and_removes(self):
        for pid in (1, 2, 3):
            self._posting(pid)
        index.refresh(self.conn, self.conn)
        self._posting(2, digest="h2", description="Changed description")
        self._posting(3, status="closed")
        self._posting(4)
        stats = index.refresh(self.conn, self.conn)
        self.assertEqual((stats["added"], stats["updated"], stats["unchanged"], stats["removed"]), (1, 1, 1, 1))
        self.assertEqual(self._indexed(), {1: "h1", 2: "h2", 4: "h1"})

    def test_unchanged_rows_are_never_read_in_full(self):
        for pid in range(1, 1201):
            self._posting(pid)
        index.refresh(self.conn, self.conn)
        self._posting(7, digest="h2")
        source = _Tracing(self.conn)
        stats = index.refresh(self.conn, source)
        self.assertEqual((stats["updated"], stats["unchanged"]), (1, 1199))
        full_reads = [s for s in source.statements if "id IN (" in s]
        self.assertEqual(len(full_reads), 1)          # one batch, for the one changed id

    def test_changed_rows_are_read_in_batches(self):
        for pid in range(1, 1201):
            self._posting(pid)
        source = _Tracing(self.conn)
        stats = index.refresh(self.conn, source)
        self.assertEqual(stats["added"], 1200)
        full_reads = [s for s in source.statements if "id IN (" in s]
        self.assertEqual(len(full_reads), 3)          # 1200 ids, 500 per batch

    def test_posting_closed_between_the_passes_is_removed(self):
        for pid in (1, 2):
            self._posting(pid)
        index.refresh(self.conn, self.conn)
        self._posting(2, digest="h2")

        class ClosesAfterHashes(_Tracing):
            def execute(inner, sql, params=()):
                if "id IN (" in sql:     # pass two: posting 2 closes first
                    self.conn.execute("UPDATE postings SET status = 'closed' WHERE id = 2")
                return super().execute(sql, params)

        stats = index.refresh(self.conn, ClosesAfterHashes(self.conn))
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(set(self._indexed()), {1})


if __name__ == "__main__":
    unittest.main()
