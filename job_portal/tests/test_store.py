"""Backend tests for job_portal.store's upsert_posting. Stdlib unittest,
real temp SQLite database (store.py writes SQL directly, nothing to fake).

    ./venv/bin/python -m unittest discover -s job_portal/tests
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from job_portal import db
from job_portal.models import JobPosting
from job_portal.store import upsert_posting


class CountriesPersisted(unittest.TestCase):
    """Real bug (found 2026-09-16, live): `countries` was added to the
    schema, JobPosting.row(), and the one-time backfill_countries.py script
    when geo.py shipped (2026-09-07) - but never added to store.py's
    _POSTING_COLUMNS, so every ongoing sync since that day silently
    dropped the computed country for every new/changed posting. A user
    filtering by country=USA + posted-within-7-days saw the eligible pool
    collapse from hundreds/day to single digits, one sync cycle after the
    feature shipped, because virtually nothing synced since then had a
    resolved country at all."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _posting(self, external_id="job-1", **overrides):
        fields = dict(
            source_ats="greenhouse", board_token="acme", external_id=external_id,
            title="Backend Engineer", company_name="Acme Corp",
            description_text="Python backend role.", employment_type="Full-time",
            locations=["New York, NY, United States"], posted_at="2026-09-16T00:00:00Z",
        )
        fields.update(overrides)
        return JobPosting(**fields)

    def test_countries_persisted_on_new_posting(self):
        upsert_posting(self.conn, self._posting())
        self.conn.commit()
        row = self.conn.execute(
            "SELECT countries FROM postings WHERE external_id = 'job-1'"
        ).fetchone()
        self.assertEqual(row["countries"], '["United States"]')

    def test_countries_persisted_on_changed_posting(self):
        upsert_posting(self.conn, self._posting())
        self.conn.commit()
        upsert_posting(self.conn, self._posting(title="Backend Engineer II"))
        self.conn.commit()
        row = self.conn.execute(
            "SELECT countries, title FROM postings WHERE external_id = 'job-1'"
        ).fetchone()
        self.assertEqual(row["countries"], '["United States"]')
        self.assertEqual(row["title"], "Backend Engineer II")

    def test_country_filter_actually_finds_the_posting(self):
        # The real symptom: search.py's country filter does an exact
        # json_each match against `countries`, so this is the end-to-end
        # proof the fix actually closes the gap the user hit.
        from job_portal.search import Filters, search_count
        upsert_posting(self.conn, self._posting())
        self.conn.commit()
        f = Filters(country="United States", limit=10)
        self.assertEqual(search_count(self.conn, f), 1)

    def test_countries_recomputed_if_locations_change(self):
        upsert_posting(self.conn, self._posting())
        self.conn.commit()
        upsert_posting(self.conn, self._posting(locations=["Berlin, Germany"]))
        self.conn.commit()
        row = self.conn.execute(
            "SELECT countries FROM postings WHERE external_id = 'job-1'"
        ).fetchone()
        self.assertEqual(row["countries"], '["Germany"]')


if __name__ == "__main__":
    unittest.main()
