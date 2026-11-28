"""Keyword searches read their matches from idx_postings_lookup, not from full
rows (2026-10-01: a common word with a country filter took 4 to 12 seconds on a
cold cache, walking every match's description to reach `countries`).

    ./venv/bin/python -m unittest job_portal.tests.test_search_index
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from job_portal import db

COUNT_WITH_COUNTRY = (
    "SELECT COUNT(DISTINCT COALESCE(dedupe_fingerprint, 'id-' || id)) FROM postings WHERE status = 'open' "
    "AND id IN (SELECT rowid FROM postings_fts WHERE postings_fts MATCH ?) "
    "AND EXISTS (SELECT 1 FROM json_each(postings.countries) WHERE value = ?)"
)


class LookupIndex(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "t.db"
        db.init_db(self.path)

    def conn(self):
        return sqlite3.connect(self.path)

    def test_a_fresh_database_has_it(self):
        with self.conn() as c:
            self.assertTrue(c.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_postings_lookup'").fetchone())

    def test_analyzed_once_where_statistics_are_kept_and_then_used(self):
        c = self.conn()
        for i in range(50):                      # ANALYZE records nothing for an empty table
            c.execute("INSERT INTO postings (source_ats, board_token, external_id, first_seen_at, last_seen_at, "
                      "content_hash, status, title, countries) VALUES ('greenhouse', 'b', ?, '2026-10-01', "
                      "'2026-10-01', 'h', 'open', 'Engineer', '[\"US\"]')", (str(i),))
        c.commit()
        c.execute("ANALYZE")                     # a store that keeps statistics...
        c.execute("DELETE FROM sqlite_stat1 WHERE idx = 'idx_postings_lookup'")   # ...but none for the new index
        c.commit(); c.close()
        db.init_db(self.path)
        c = self.conn()
        self.assertTrue(c.execute("SELECT 1 FROM sqlite_stat1 WHERE idx = 'idx_postings_lookup'").fetchone())
        plan = " ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + COUNT_WITH_COUNTRY, ['"engineer"', "US"]))
        c.close()
        self.assertIn("COVERING INDEX idx_postings_lookup", plan)

    def test_a_database_without_statistics_is_not_analyzed(self):
        with self.conn() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone())


if __name__ == "__main__":
    unittest.main()


class KeywordSearchesNameIt(unittest.TestCase):
    """The planner would not choose idx_postings_lookup with production's
    statistics (20 s instead of 0.3 s), so keyword searches name it."""

    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "t.db"
        db.init_db(self.path)
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()

    def test_keyword_searches_use_it_and_browsing_does_not(self):
        from job_portal import search
        self.assertEqual(search._postings_source(self.conn, ["status = 'open'", search._FTS_MATCH]),
                         "postings INDEXED BY idx_postings_lookup")
        self.assertEqual(search._postings_source(self.conn, ["status = 'open'"]), "postings")

    def test_falls_back_when_the_index_is_missing(self):
        from job_portal import search
        self.conn.execute("DROP INDEX idx_postings_lookup")
        self.assertEqual(search._postings_source(self.conn, [search._FTS_MATCH]), "postings")
