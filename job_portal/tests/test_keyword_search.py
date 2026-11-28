"""Word aware keyword search (textmatch.py), the full text index (fts.py) and the
work authorization filters (workauth.py), end to end through upsert_posting and
search() on a real temporary database.

    ./venv/bin/python -m unittest job_portal.tests.test_keyword_search
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from job_portal import db, fts, search as search_mod, textmatch
from job_portal.models import JobPosting
from job_portal.search import Filters, search, search_count
from job_portal.store import upsert_posting

POSTINGS = [
    # external_id, title, description
    ("1", "Senior Java Developer", "Build services in Java and Spring. Must be a U.S. citizen."),
    ("2", "JavaScript Engineer", "React and TypeScript on the web. We do sponsor visas!"),
    ("3", "Maintenance Technician", "Maintain equipment and send email reports. Sponsorship is not available."),
    ("4", "AI Engineer", "Train AI models with PyTorch. Active TS/SCI clearance required."),
    ("5", "Software Engineering Intern", "Summer internship for students. KPFF participates in E-Verify."),
    ("6", "Internal Tools Engineer", "Build internal tools for international teams."),
    ("7", "Machine Learning Engineer", "Machine learning in production with Python."),
    ("8", "Full Stack Developer", "Full-stack work across C++ and Go services."),
]


def posting(ext: str, title: str, text: str) -> JobPosting:
    return JobPosting(source_ats="greenhouse", board_token="acme", external_id=ext, title=title,
                      company_name="Acme", description_text=text, locations=["Austin, TX, United States"],
                      posted_at="2026-09-20T00:00:00Z")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = Path(tempfile.mkdtemp())
        cls.db_path = cls.tmpdir / "t.db"
        db.init_db(cls.db_path)
        cls.conn = db.connect(cls.db_path)
        for ext, title, text in POSTINGS:
            upsert_posting(cls.conn, posting(ext, title, text))
        cls.conn.commit()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def titles(self, **kw) -> set[str]:
        return {r["title"] for r in search(self.conn, Filters(**kw))}


class KeywordMatching(Base):
    def test_index_exists_on_a_new_database(self):
        self.assertTrue(fts.exists(self.conn))

    def test_java_does_not_match_javascript(self):
        self.assertEqual(self.titles(query="java"), {"Senior Java Developer"})

    def test_ai_is_a_word_not_letters_inside_maintain(self):
        self.assertEqual(self.titles(query="ai"), {"AI Engineer"})

    def test_endings_still_match(self):
        self.assertIn("Software Engineering Intern", self.titles(query="engineer"))

    def test_phrase_and_or(self):
        self.assertEqual(self.titles(query='"machine learning"'), {"Machine Learning Engineer"})
        self.assertEqual(self.titles(query="pytorch OR python"), {"AI Engineer", "Machine Learning Engineer"})
        self.assertEqual(self.titles(query="react OR pytorch engineer"), {"JavaScript Engineer", "AI Engineer"})

    def test_symbols_and_hyphens(self):
        self.assertEqual(self.titles(query="c++"), {"Full Stack Developer"})
        self.assertEqual(self.titles(query="full-stack"), {"Full Stack Developer"})

    def test_exclude_intern_keeps_internal_and_international(self):
        got = self.titles(query="engineer", exclude="intern")
        self.assertNotIn("Software Engineering Intern", got)
        self.assertIn("Internal Tools Engineer", got)

    def test_title_only(self):
        self.assertEqual(self.titles(query="java", title_only=True), {"Senior Java Developer"})
        self.assertEqual(self.titles(query="spring", title_only=True), set())

    def test_punctuation_only_query_matches_nothing(self):
        self.assertEqual(self.titles(query="---"), set())

    def test_count_agrees_with_search(self):
        for q in ("engineer", "java", "pytorch OR python"):
            with self.subTest(q=q):
                f = Filters(query=q)
                self.assertEqual(search_count(self.conn, f), len(search(self.conn, f)))

    def test_fallback_without_index_gives_the_same_answers(self):
        original = fts.available
        fts.available = lambda conn: False
        try:
            for kw in ({"query": "java"}, {"query": "ai"}, {"query": "engineer", "exclude": "intern"},
                       {"query": '"machine learning"'}, {"query": "pytorch OR python"}, {"query": "c++"}):
                with self.subTest(kw=kw):
                    fallback = self.titles(**kw)
                    fts.available = original
                    indexed = self.titles(**kw)
                    fts.available = lambda conn: False
                    self.assertEqual(fallback, indexed)
        finally:
            fts.available = original


class IndexFollowsWrites(Base):
    def test_update_and_delete_reach_the_index(self):
        upsert_posting(self.conn, posting("9", "Rust Engineer", "Systems work in Rust."))
        self.conn.commit()
        self.assertEqual(self.titles(query="rust"), {"Rust Engineer"})
        upsert_posting(self.conn, posting("9", "Rust Engineer", "Systems work in Zig now."))
        self.conn.commit()
        self.assertEqual(self.titles(query="zig"), {"Rust Engineer"})
        self.assertEqual(self.titles(query="rust", title_only=False) - {"Rust Engineer"}, set())
        self.conn.execute("DELETE FROM postings WHERE external_id = '9'")
        self.conn.commit()
        self.assertEqual(self.titles(query="zig"), set())
        # Raises sqlite3.DatabaseError if the index disagrees with postings.
        self.conn.execute("INSERT INTO postings_fts(postings_fts) VALUES ('integrity-check')")


class ResultCache(Base):
    def test_a_write_is_never_answered_from_the_cache(self):
        f = Filters(query="kotlin")
        self.assertEqual(search_count(self.conn, f), 0)
        self.assertEqual(search_count(self.conn, f), 0)   # second call is a cache hit
        upsert_posting(self.conn, posting("20", "Kotlin Engineer", "Android apps in Kotlin."))
        self.conn.commit()
        self.assertEqual(search_count(self.conn, f), 1)
        self.assertEqual({r["title"] for r in search(self.conn, f)}, {"Kotlin Engineer"})


class HideSeen(Base):
    def test_hides_sent_and_downloaded_jobs_and_their_location_variants(self):
        from job_portal import accounts
        accounts.create(self.conn, "hs-user", "a long password 123")
        ids = {r["title"]: r["id"] for r in self.conn.execute("SELECT id, title FROM postings")}
        # Same role, another city: same dedupe fingerprint as posting 7.
        variant = posting("7b", "Machine Learning Engineer", "Machine learning in production with Python.")
        variant.locations = ["Boston, MA, United States"]
        upsert_posting(self.conn, variant)
        self.conn.execute("INSERT INTO downloads (user_slug, posting_id, downloaded_at) VALUES ('hs-user', ?, 'x')",
                          (ids["Senior Java Developer"],))
        self.conn.execute("INSERT INTO job_flockara_status (user_slug, posting_id, status, updated_at) "
                          "VALUES ('hs-user', ?, 'queued', 'x')", (ids["Machine Learning Engineer"],))
        self.conn.commit()
        got = {r["title"] for r in search(self.conn, Filters(hide_seen_by="hs-user"))}
        self.assertNotIn("Senior Java Developer", got)
        self.assertNotIn("Machine Learning Engineer", got)          # neither city
        self.assertIn("AI Engineer", got)
        other = {r["title"] for r in search(self.conn, Filters(hide_seen_by="someone-else"))}
        self.assertIn("Senior Java Developer", other)


class WorkAuthFilters(Base):
    def test_flags_persisted_at_ingest(self):
        got = {r["external_id"]: r["work_auth"] for r in self.conn.execute("SELECT external_id, work_auth FROM postings")}
        self.assertTrue(got["1"] & 1)       # citizen
        self.assertTrue(got["4"] & 2)       # clearance
        self.assertTrue(got["3"] & 4)       # no sponsorship
        self.assertTrue(got["2"] & 8)       # sponsors
        self.assertTrue(got["5"] & 16)      # E-Verify

    def test_hide_and_only(self):
        every = self.titles()
        self.assertNotIn("Senior Java Developer", self.titles(wa_citizen="hide"))
        self.assertEqual(self.titles(wa_citizen="only"), {"Senior Java Developer"})
        self.assertNotIn("AI Engineer", self.titles(wa_clearance="hide"))
        self.assertEqual(self.titles(wa_clearance="only"), {"AI Engineer"})
        self.assertNotIn("Maintenance Technician", self.titles(wa_sponsor="hide"))
        self.assertEqual(self.titles(wa_sponsor="only"), {"JavaScript Engineer"})
        self.assertEqual(self.titles(wa_everify="only"), {"Software Engineering Intern"})
        # A posting that says nothing is never hidden.
        self.assertIn("Machine Learning Engineer", self.titles(wa_citizen="hide", wa_clearance="hide", wa_sponsor="hide"))
        self.assertEqual(len(every), len(self.titles(wa_citizen="", wa_sponsor="")))


class Parsing(unittest.TestCase):
    def test_parse(self):
        groups = textmatch.parse('python "machine learning" react OR vue or')
        self.assertEqual([[t.text for t in g] for g in groups], [["python"], ["machine learning"], ["react", "vue"], ["or"]])
        self.assertTrue(groups[1][0].phrase)

    def test_clause_builder_default_is_the_fallback(self):
        clauses, _ = search_mod._build_clauses(Filters(query="java"))
        self.assertIn("wordhit", " ".join(clauses))


if __name__ == "__main__":
    unittest.main()
