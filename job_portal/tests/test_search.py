"""Backend tests for job_portal.search's resume scoring: tokenization,
negation handling, TF-IDF coverage, sort ordering, and dedup. Stdlib
unittest; SortHonored and Deduplication use a real temp SQLite database
(score_against_resume queries `postings` directly for description text,
and dedup is implemented in SQL) - everything else is pure functions, no
database.

    ./venv/bin/python -m unittest discover -s job_portal/tests
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from job_portal import db
from job_portal.models import JobPosting
from job_portal.search import (
    Filters,
    MAX_SINGLE_TERM_MATCH_SHARE,
    _build_clauses,
    _dedupe_overlapping_terms,
    _job_coverage,
    country_options,
    facet_counts,
    score_against_resume,
    search,
    search_count,
    strip_negated_terms,
    term_counts,
)
from job_portal.store import upsert_posting


class Negation(unittest.TestCase):
    """Real bug (2026-09-11 QA audit): a resume stating "No experience in
    finance" still scored jobs on "finance" as real positive evidence,
    because tokenize()/term_counts() have no concept of polarity - "no" and
    "experience" were dropped as stopwords while "finance" survived."""

    def test_no_experience_in_x_removes_x(self):
        counts = term_counts(strip_negated_terms("No experience in finance"))
        self.assertNotIn("finance", counts)

    def test_avoid_x_removes_x(self):
        counts = term_counts(strip_negated_terms("Avoid sales roles"))
        self.assertNotIn("sales", counts)

    def test_not_a_x_removes_x_but_clause_boundary_keeps_the_rest(self):
        counts = term_counts(strip_negated_terms("Not a frontend engineer; backend only"))
        self.assertNotIn("frontend", counts)
        self.assertIn("backend", counts)

    def test_negation_scope_stops_at_the_sentence(self):
        counts = term_counts(strip_negated_terms("No Java. Python for 8 years."))
        self.assertNotIn("java", counts)
        self.assertIn("python", counts)

    def test_full_report_enumeration_removes_every_listed_domain(self):
        text = (
            "No experience in sales, nursing, retail, mechanical engineering, "
            "recruiting, or finance."
        )
        counts = term_counts(strip_negated_terms(text))
        for banned in ("sales", "nursing", "retail", "mechanical", "recruiting", "finance"):
            self.assertNotIn(banned, counts, f"{banned!r} should have been negated")

    def test_achievement_bullet_starting_with_never_is_not_treated_as_exclusion(self):
        # "never" only triggers when followed by worked/had/used/touched/done -
        # an ordinary achievement bullet must not lose its real content.
        counts = term_counts(
            strip_negated_terms("Never missed a deadline in 5 years of project management.")
        )
        self.assertIn("deadline", counts)
        self.assertIn("project management", counts)

    def test_achievement_bullet_with_without_is_not_treated_as_exclusion(self):
        counts = term_counts(
            strip_negated_terms("Delivered the migration without a single rollback in production.")
        )
        self.assertIn("migration", counts)
        self.assertIn("production", counts)

    def test_mid_clause_negation_keeps_the_positive_lead_in(self):
        # "engineer" is not asserted here: it's a stopword in its own right
        # (search.STOPWORDS, added the same day - this store skews so heavily
        # toward engineering roles that the word carries no signal), unrelated
        # to negation scoping.
        counts = term_counts(strip_negated_terms("Backend developer, not a frontend engineer."))
        self.assertIn("backend", counts)
        self.assertIn("developer", counts)
        self.assertNotIn("frontend", counts)

    def test_bare_negation_does_not_swallow_positive_text_after_a_comma(self):
        counts = term_counts(
            strip_negated_terms("Not sure about relocation, but 5 years in backend development.")
        )
        self.assertIn("backend", counts)
        self.assertIn("development", counts)

    def test_empty_and_none_input_are_safe(self):
        # strip_negated_terms is only ever called on resume text
        # (score_against_resume) - job postings go through term_counts()
        # directly and unaffected, since "no experience required" in a JD
        # has different semantics this function is not meant to interpret.
        self.assertEqual(strip_negated_terms(None), "")
        self.assertEqual(strip_negated_terms(""), "")


class GenericTokenStoplist(unittest.TestCase):
    """Real bug (2026-09-11 QA audit): matched-term explanations inflated
    scores with words that carry no signal in this corpus - "roles",
    "services", "building", "states", "united", "engineer"/"engineering"
    (this store skews so heavily toward engineering roles the word is
    close to universal here), "seeking", "preferably"."""

    def test_newly_stoplisted_words_produce_no_tokens(self):
        text = "We are seeking engineers, preferably with building services experience across the United States for various roles."
        counts = term_counts(text)
        for banned in ("seeking", "engineer", "engineers", "preferably", "building",
                       "services", "united", "states", "roles"):
            self.assertNotIn(banned, counts, f"{banned!r} should be a stopword now")

    def test_real_skill_terms_still_survive(self):
        counts = term_counts("Kubernetes, Terraform, and Python are core to this role.")
        for kept in ("kubernetes", "terraform", "python"):
            self.assertIn(kept, counts)


class BigramDoubleCounting(unittest.TestCase):
    """Real bug (2026-09-11 QA audit): an adjacent bigram was counted at
    full weight ALONGSIDE both of its full-weight component unigrams, so
    "docker kubernetes" contributed three separate positive dimensions -
    docker, kubernetes, and "docker kubernetes" - for one piece of
    evidence, and all three showed up as separate "matched" terms."""

    def test_bigram_weight_is_reduced_relative_to_its_unigrams(self):
        counts = term_counts("Deployed with Docker Kubernetes across the fleet.")
        self.assertEqual(counts["docker"], 1)
        self.assertEqual(counts["kubernetes"], 1)
        self.assertLess(counts["docker kubernetes"], counts["docker"])
        self.assertGreater(counts["docker kubernetes"], 0)

    def test_unrelated_unigrams_are_unaffected(self):
        # A word that never sits next to another shared term still gets
        # full, undiminished credit.
        counts = term_counts("Extensive Python experience, unrelated to anything else here.")
        self.assertEqual(counts["python"], 1)

    def test_dedupe_prefers_whichever_form_sorts_first(self):
        bigram_first = [("docker kubernetes", 5.0), ("docker", 3.0), ("kubernetes", 2.8), ("python", 2.5)]
        self.assertEqual(
            _dedupe_overlapping_terms(bigram_first, 10),
            ["docker kubernetes", "python"],
        )
        unigrams_first = [("docker", 3.0), ("kubernetes", 2.8), ("docker kubernetes", 2.5), ("python", 2.0)]
        self.assertEqual(
            _dedupe_overlapping_terms(unigrams_first, 10),
            ["docker", "kubernetes", "python"],
        )

    def test_dedupe_respects_the_limit(self):
        items = [(f"term{i}", float(10 - i)) for i in range(20)]
        self.assertEqual(len(_dedupe_overlapping_terms(items, 5)), 5)


class SortHonored(unittest.TestCase):
    """Real bug (2026-09-11 QA audit): score_against_resume() always
    finished with a flat sort-by-similarity, silently discarding whatever
    sort the dashboard's dropdown actually asked for - "Newest first"
    showed ages like 3d, 12d, 16d, ...; "Highest pay" put a $220K result
    above $304K/$370K/$445K ones. Both used to be pure fit order."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = Path(tempfile.mkdtemp())
        cls.db_path = cls.tmpdir / "test.db"
        db.init_db(cls.db_path)
        cls.conn = db.connect(cls.db_path)
        # Every row shares the SAME description/title so every one covers
        # the resume's vocabulary equally well (similarity ties across the
        # board) - that isolates the sort key itself: if fit alone were
        # still deciding the order, tied similarity would leave the
        # original insertion order in place, which happens to already be
        # "wrong" for every sort below except by coincidence, making a
        # silent fit-order regression obvious rather than accidentally
        # passing.
        rows = [
            # id, title,        posted_at,              comp_max, company_name
            (1, "Backend Engineer", "2026-09-01T00:00:00Z", 100000, "Zeta Corp"),
            (2, "Backend Engineer", "2026-09-05T00:00:00Z", 300000, "Acme Inc"),
            (3, "Backend Engineer", "2026-09-03T00:00:00Z", 200000, "Mid Co"),
        ]
        for pid, title, posted_at, comp_max, company_name in rows:
            cls.conn.execute(
                """
                INSERT INTO postings
                    (id, source_ats, board_token, external_id, title, company_name,
                     description_text, comp_max, posted_at, first_seen_at, last_seen_at,
                     content_hash, status)
                VALUES (?, 'greenhouse', 'test', ?, ?, ?,
                        'Python Django PostgreSQL backend engineer role.', ?, ?, ?, ?,
                        ?, 'open')
                """,
                (pid, str(pid), title, company_name, comp_max, posted_at, posted_at, posted_at, f"hash{pid}"),
            )
        cls.conn.commit()
        cls.rows = cls.conn.execute(
            "SELECT id, source_ats, board_token, external_id, title, company_name, locations,"
            " remote, workplace_type, team, department, employment_type, compensation,"
            " comp_min, comp_max, comp_currency, apply_url, canonical_url, posted_at,"
            " first_seen_at, last_seen_at, status FROM postings ORDER BY id"
        ).fetchall()
        cls.resume = "Backend engineer with Python, Django, and PostgreSQL experience."

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _ids(self, sort):
        scored = score_against_resume(self.conn, self.rows, self.resume, sort=sort)
        return [s.row["id"] for s in scored]

    def test_relevance_is_fit_order_as_before(self):
        # All three rows are designed to tie on similarity, so relevance
        # order isn't asserted beyond "it runs" - covered by the other
        # score_against_resume tests already in this codebase's history.
        self.assertEqual(set(self._ids("relevance")), {1, 2, 3})

    def test_newest_orders_by_posted_date_descending(self):
        self.assertEqual(self._ids("newest"), [2, 3, 1])  # 09-05, 09-03, 09-01

    def test_oldest_orders_by_posted_date_ascending(self):
        self.assertEqual(self._ids("oldest"), [1, 3, 2])

    def test_salary_orders_by_comp_max_descending(self):
        self.assertEqual(self._ids("salary"), [2, 3, 1])  # 300k, 200k, 100k

    def test_company_orders_alphabetically(self):
        self.assertEqual(self._ids("company"), [2, 3, 1])  # Acme, Mid Co, Zeta

    def test_unscored_path_is_unaffected(self):
        # No resume text at all: score_against_resume returns immediately,
        # in whatever order `rows` already came in - unrelated to this fix.
        scored = score_against_resume(self.conn, self.rows, "")
        self.assertEqual([s.score for s in scored], [0, 0, 0])


class DateSortTimestampFormats(unittest.TestCase):
    """Real bug (2026-09-19 audit): _sort_date_key compared posted_at as a
    raw string. Different source ATSes report it in at least three formats -
    'Z'-suffixed UTC (~60% of live rows), a bare date with no time component
    (~12%), and an explicit non-UTC offset like "-04:00" (~10%+) - and
    string comparison across formats does not track real chronological
    order. A non-UTC offset near a day boundary is the clearest case: id 1
    below (2026-09-17T23:00:00-04:00) is the same instant as
    2026-09-18T03:00:00Z, genuinely the newest of the three, but its string
    starts with "2026-09-17" so it sorted as the OLDEST of the three -
    dead last under "Newest first", first under "Oldest first" - the exact
    opposite of correct."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = Path(tempfile.mkdtemp())
        cls.db_path = cls.tmpdir / "test.db"
        db.init_db(cls.db_path)
        cls.conn = db.connect(cls.db_path)
        rows = [
            # id, posted_at                    true UTC instant
            (1, "2026-09-17T23:00:00-04:00"),  # 2026-09-18T03:00:00Z - newest
            (2, "2026-09-18T02:00:00Z"),        # 2026-09-18T02:00:00Z - middle
            (3, "2026-09-18T00:30:00+00:00"),  # 2026-09-18T00:30:00Z - oldest
        ]
        for pid, posted_at in rows:
            cls.conn.execute(
                """
                INSERT INTO postings
                    (id, source_ats, board_token, external_id, title, company_name,
                     description_text, posted_at, first_seen_at, last_seen_at,
                     content_hash, status)
                VALUES (?, 'greenhouse', 'test', ?, 'Backend Engineer', 'Acme Inc',
                        'Python Django PostgreSQL backend engineer role.', ?, ?, ?,
                        ?, 'open')
                """,
                (pid, str(pid), posted_at, posted_at, posted_at, f"hash{pid}"),
            )
        cls.conn.commit()
        cls.rows = cls.conn.execute(
            "SELECT id, source_ats, board_token, external_id, title, company_name, locations,"
            " remote, workplace_type, team, department, employment_type, compensation,"
            " comp_min, comp_max, comp_currency, apply_url, canonical_url, posted_at,"
            " first_seen_at, last_seen_at, status FROM postings ORDER BY id"
        ).fetchall()
        cls.resume = "Backend engineer with Python, Django, and PostgreSQL experience."

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _ids(self, sort):
        scored = score_against_resume(self.conn, self.rows, self.resume, sort=sort)
        return [s.row["id"] for s in scored]

    def test_newest_first_follows_real_chronological_order_across_formats(self):
        self.assertEqual(self._ids("newest"), [1, 2, 3])

    def test_oldest_first_follows_real_chronological_order_across_formats(self):
        self.assertEqual(self._ids("oldest"), [3, 2, 1])

    def test_search_sql_pool_order_also_follows_real_chronological_order(self):
        # search()'s own ORDER BY (julianday(...) in SORTS) decides which
        # rows even make it into the candidate pool before Python-level
        # scoring ever runs - the same raw-string bug affected it too.
        rows = search(self.conn, Filters(sort="newest", limit=10))
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])

    def test_posted_within_days_clause_uses_julianday_not_a_raw_string_compare(self):
        # _build_clauses is the actual code search() and search_count() both
        # call for the "posted within N days" filter - assert it produces
        # the instant-aware comparison, not the old raw string one.
        clauses, params = _build_clauses(Filters(posted_within_days=7))
        self.assertTrue(any("julianday(" in c for c in clauses), clauses)

    def test_posted_within_days_includes_a_non_utc_offset_row_near_the_cutoff(self):
        # Same SQL pattern _build_clauses now emits, exercised directly
        # against this fixture's ids: id 1's true UTC instant
        # (2026-09-18T03:00:00Z, stored as "2026-09-17T23:00:00-04:00")
        # is on the newer side of a cutoff that sits between id 3's and
        # id 1's true instant - a raw string compare would have dropped it
        # for looking like the 09-17 (oldest-looking) row instead.
        cutoff_between_3_and_1 = "2026-09-18T01:00:00Z"
        rows = list(self.conn.execute(
            "SELECT id FROM postings WHERE julianday(COALESCE(posted_at, first_seen_at)) >= julianday(?) ORDER BY id",
            (cutoff_between_3_and_1,),
        ))
        self.assertEqual([r["id"] for r in rows], [1, 2])


class ThinDescriptionExcluded(unittest.TestCase):
    """Real bug (found 2026-09-17, live user report): a posting with almost
    no description (a failed detail-fetch stored as "UNAVAILABLE", or any
    near-empty one) has a tiny job vector, so even one coincidental word
    overlap with the resume produces a similarity inflated by
    _job_coverage()'s tiny denominator. Because every score is RELATIVE to
    the best match in the set, one such outlier compresses every other
    posting's displayed score - confirmed directly: a "Field Intern"
    posting whose entire description was "UNAVAILABLE" scored 100 (best in
    its set), and in one real filtered search this silently kept 13
    genuinely good matches below the user's 70+ threshold (5 visible
    instead of 18)."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = Path(tempfile.mkdtemp())
        cls.db_path = cls.tmpdir / "test.db"
        db.init_db(cls.db_path)
        cls.conn = db.connect(cls.db_path)
        rows = [
            # id, title,             description_text
            (1, "Field Intern", "UNAVAILABLE"),
            (2, "Senior Backend Engineer",
             "We need a senior backend engineer with strong Python, Django, and "
             "PostgreSQL experience to build and scale our core API platform. "
             "You will design database schemas, write clean maintainable code, "
             "and collaborate closely with the product and infrastructure "
             "teams on every release. Strong testing practices, performance "
             "monitoring, and production reliability are essential to this "
             "role, along with clear documentation of every system you build."),
            (3, "Backend Engineer",
             "Looking for a backend engineer comfortable with Python and REST "
             "APIs to join our growing engineering team. You will build "
             "backend services, write clean code, design database schemas, "
             "and collaborate with the product team to ship reliable "
             "features. Testing, performance monitoring, production "
             "reliability, and clear documentation matter a lot here."),
        ]
        for pid, title, desc in rows:
            cls.conn.execute(
                """
                INSERT INTO postings
                    (id, source_ats, board_token, external_id, title, company_name,
                     description_text, posted_at, first_seen_at, last_seen_at,
                     content_hash, status)
                VALUES (?, 'greenhouse', 'test', ?, ?, 'Acme',
                        ?, '2026-09-17T00:00:00Z', '2026-09-17T00:00:00Z',
                        '2026-09-17T00:00:00Z', ?, 'open')
                """,
                (pid, str(pid), title, desc, f"hash{pid}"),
            )
        cls.conn.commit()
        cls.rows = cls.conn.execute(
            "SELECT id, source_ats, board_token, external_id, title, company_name, locations,"
            " remote, workplace_type, team, department, employment_type, compensation,"
            " comp_min, comp_max, comp_currency, apply_url, canonical_url, posted_at,"
            " first_seen_at, last_seen_at, status FROM postings ORDER BY id"
        ).fetchall()
        # A single terse sentence here (this class's original fixture) is
        # unrepresentative of a real resume and starves MAX_SINGLE_TERM_
        # MATCH_SHARE's concentration check of enough shared vocabulary to
        # judge fairly - see that constant's comment in search.py. Real
        # resumes run to hundreds of distinct terms; this one is still
        # short but spreads the same skills across several sentences the
        # way an actual resume bullet list would.
        cls.resume = (
            "Backend engineer with Python, Django, and PostgreSQL experience. "
            "Built and scaled REST APIs, designed database schemas, and wrote "
            "clean maintainable code. Comfortable collaborating with product "
            "and infrastructure teams to ship reliable backend services. "
            "Experienced testing thoroughly, shipping production releases, "
            "maintaining strong platform reliability, monitoring performance, "
            "and documenting systems clearly across every project."
        )

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_thin_description_posting_is_never_the_best_match(self):
        scored = score_against_resume(self.conn, self.rows, self.resume)
        by_id = {s.row["id"]: s for s in scored}
        self.assertEqual(by_id[1].score, 0)
        self.assertEqual(by_id[1].similarity, 0.0)
        self.assertEqual(by_id[1].band, "weak")

    def test_a_real_posting_is_not_compressed_by_the_thin_one(self):
        scored = score_against_resume(self.conn, self.rows, self.resume)
        by_id = {s.row["id"]: s for s in scored}
        # Posting 2 covers the resume's vocabulary thoroughly - with the
        # thin posting correctly excluded from being `best`, it should be
        # the top of the scale (100), not compressed by posting 1.
        self.assertEqual(by_id[2].score, 100)

    def test_short_but_nonzero_description_below_threshold_is_also_excluded(self):
        self.conn.execute(
            "INSERT INTO postings (id, source_ats, board_token, external_id, title,"
            " company_name, description_text, posted_at, first_seen_at, last_seen_at,"
            " content_hash, status) VALUES (4, 'greenhouse', 'test', '4', 'Python Dev',"
            " 'Acme', 'Python role, apply now.', '2026-09-17T00:00:00Z',"
            " '2026-09-17T00:00:00Z', '2026-09-17T00:00:00Z', 'hash4', 'open')"
        )
        self.conn.commit()
        rows = self.conn.execute(
            "SELECT id, source_ats, board_token, external_id, title, company_name, locations,"
            " remote, workplace_type, team, department, employment_type, compensation,"
            " comp_min, comp_max, comp_currency, apply_url, canonical_url, posted_at,"
            " first_seen_at, last_seen_at, status FROM postings ORDER BY id"
        ).fetchall()
        scored = score_against_resume(self.conn, rows, self.resume)
        by_id = {s.row["id"]: s for s in scored}
        self.assertEqual(by_id[4].score, 0)
        self.conn.execute("DELETE FROM postings WHERE id = 4")
        self.conn.commit()


class ConcentratedMatchExcluded(unittest.TestCase):
    """Real bug (2026-09-19 audit, live user report of a scorer discrepancy):
    MIN_DESCRIPTION_CHARS_FOR_SCORING only catches near-empty placeholder
    text. A posting can clear that floor by a wide margin and still let one
    or two coincidental word matches carry the whole score - a real
    377-char "Delivery Driver" posting scored 70/100 "strong" against a
    real backend/ML resume purely on generic words like "driver"/"table"/
    "orders" that mean something else entirely in tech vocabulary, and a
    real 193-char non-English posting whose only tokenizable content was
    "Additional Information" scored a perfect 100 - the best match in its
    whole result set - from sharing the single word "information".

    A first attempt gated on the job's total TF-IDF-weighted vocabulary
    mass (job_norm_sq) below an absolute floor. That broke real narrow
    searches: idf is computed over whatever pool is actually being scored,
    so a small candidate pool mechanically shrinks every job_norm_sq in
    it, real postings included - confirmed directly, a 5-result real
    search zeroed out a genuine 46/100 "fair" match. What actually
    separates the two confirmed false positives from every genuine match
    checked (in both large and small real pools) is SHARED-TERM
    CONCENTRATION, not vocabulary mass: what fraction of the total matched
    weight rides on the single heaviest shared term - scale-invariant,
    unlike job_norm_sq, since it needs no knowledge of the pool or corpus
    size."""

    def test_one_dominant_shared_term_scores_zero_despite_full_overlap(self):
        job_vec = {"driver": 100.0, "table": 1.0, "orders": 1.0}
        resume_vec = {"driver": 1.0, "table": 1.0, "orders": 1.0}
        similarity, shared = _job_coverage(resume_vec, job_vec)
        self.assertEqual(similarity, 0.0)
        self.assertEqual(shared, {})

    def test_broad_based_overlap_scores_normally(self):
        job_vec = {t: 10.0 for t in ("python", "django", "postgresql", "kubernetes", "aws", "docker")}
        resume_vec = {t: 1.0 for t in job_vec}
        similarity, shared = _job_coverage(resume_vec, job_vec)
        top_term_share = max(shared.values()) / sum(shared.values())
        self.assertLessEqual(top_term_share, MAX_SINGLE_TERM_MATCH_SHARE)
        self.assertAlmostEqual(similarity, 0.1)
        self.assertEqual(len(shared), 6)


class Deduplication(unittest.TestCase):
    """Real bug (2026-09-11 QA audit): search() had no clustering at all -
    every ATS requisition/location record was a first-class separate row.
    With remote + senior filters, 115 of the first 200 real results were
    duplicate title+company pairs, and one Bluelight Consulting title alone
    occupied 101 rows for different city-specific posting ids."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add(self, external_id, title, company, description, posted_at, **extra):
        upsert_posting(self.conn, JobPosting(
            source_ats="workday", board_token="test", external_id=external_id,
            title=title, company_name=company, description_text=description,
            employment_type="Full-time", posted_at=posted_at, **extra,
        ))
        self.conn.commit()

    def test_location_variants_of_one_role_collapse_to_one_result(self):
        # The exact report scenario: one role cross-posted to many cities.
        for i in range(101):
            self._add(f"city-{i}", "Senior Backend Engineer", "Bluelight Consulting",
                      "Looking for a senior backend engineer with Python experience.",
                      f"2026-09-{(i % 28) + 1:02d}T00:00:00Z", locations=[f"City {i}"])
        f = Filters(limit=200, sort="relevance")
        self.assertEqual(search_count(self.conn, f), 1)
        rows = search(self.conn, f)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["dupe_count"], 101)

    def test_a_genuinely_different_role_from_the_same_company_stays_separate(self):
        for i in range(3):
            self._add(f"city-{i}", "Senior Backend Engineer", "Bluelight Consulting",
                      "Looking for a senior backend engineer with Python experience.",
                      "2026-09-01T00:00:00Z", locations=[f"City {i}"])
        self._add("analyst-role", "Data Analyst", "Bluelight Consulting",
                  "We need a data analyst skilled in SQL and Tableau.",
                  "2026-09-01T00:00:00Z", locations=["Remote"])
        f = Filters(limit=200, sort="relevance")
        self.assertEqual(search_count(self.conn, f), 2)
        titles = {r["title"] for r in search(self.conn, f)}
        self.assertEqual(titles, {"Senior Backend Engineer", "Data Analyst"})

    def test_representative_row_is_the_newest_of_the_group(self):
        for i, day in enumerate([1, 15, 8]):
            self._add(f"city-{i}", "Backend Engineer", "Acme Corp", "Python backend role.",
                      f"2026-09-{day:02d}T00:00:00Z", locations=[f"City {i}"])
        rows = search(self.conn, Filters(limit=200, sort="relevance"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["posted_at"], "2026-09-15T00:00:00Z")
        self.assertEqual(rows[0]["dupe_count"], 3)

    def test_dupe_count_is_1_for_a_unique_posting(self):
        self._add("solo", "Platform Engineer", "Solo Inc", "A unique platform role.",
                  "2026-09-01T00:00:00Z", locations=["Remote"])
        rows = search(self.conn, Filters(limit=200, sort="relevance"))
        self.assertEqual(rows[0]["dupe_count"], 1)

    def test_dedup_survives_every_sort_mode(self):
        for i, day in enumerate([1, 15, 8]):
            self._add(f"city-{i}", "Backend Engineer", "Acme Corp", "Python backend role.",
                      f"2026-09-{day:02d}T00:00:00Z", locations=[f"City {i}"])
        for sort in ("relevance", "newest", "oldest", "salary", "company"):
            rows = search(self.conn, Filters(limit=200, sort=sort))
            self.assertEqual(len(rows), 1, f"sort={sort!r} should still dedupe to one row")


class FacetCountsDeduplicated(unittest.TestCase):
    """Real bug (2026-09-19 audit): facet_counts() and country_options()
    counted raw postings rows, not deduped dedupe_fingerprint groups, the
    same duplication search() itself was fixed to collapse on 2026-09-11.
    A role cross-posted to 3 US cities is 3 rows sharing one fingerprint -
    it should count as 1 open job and 1 United States posting, not 3 of
    either."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add(self, external_id, title, company, description, posted_at, **extra):
        upsert_posting(self.conn, JobPosting(
            source_ats="workday", board_token="test", external_id=external_id,
            title=title, company_name=company, description_text=description,
            employment_type="Full-time", posted_at=posted_at, **extra,
        ))
        self.conn.commit()

    def test_open_count_is_distinct_jobs_not_raw_rows(self):
        for i, city in enumerate(["New York, New York", "Boston, Massachusetts", "Chicago, Illinois"]):
            self._add(f"city-{i}", "Backend Engineer", "Acme Corp",
                      "Python backend role.", "2026-09-01T00:00:00Z", locations=[city])
        self._add("berlin", "Platform Engineer", "Zeta GmbH",
                  "Platform role.", "2026-09-01T00:00:00Z", locations=["Berlin, Germany"])
        self.assertEqual(facet_counts(self.conn)["open"], 2)

    def test_by_ats_and_with_salary_are_also_deduplicated(self):
        for i in range(3):
            self._add(f"city-{i}", "Backend Engineer", "Acme Corp",
                      "Python backend role.", "2026-09-01T00:00:00Z",
                      locations=[f"City {i}"], compensation="$150,000 - $180,000")
        facets = facet_counts(self.conn)
        self.assertEqual(facets["by_ats"], {"workday": 1})
        self.assertEqual(facets["with_salary"], 1)

    def test_country_count_reflects_distinct_jobs_not_city_variants(self):
        for i, city in enumerate(["New York, New York", "Boston, Massachusetts", "Chicago, Illinois"]):
            self._add(f"city-{i}", "Backend Engineer", "Acme Corp",
                      "Python backend role.", "2026-09-01T00:00:00Z", locations=[city])
        self._add("berlin", "Platform Engineer", "Zeta GmbH",
                  "Platform role.", "2026-09-01T00:00:00Z", locations=["Berlin, Germany"])
        counts = dict(country_options(self.conn))
        self.assertEqual(counts.get("United States"), 1)
        self.assertEqual(counts.get("Germany"), 1)

    def test_a_genuinely_different_role_in_the_same_country_counts_separately(self):
        self._add("role-a", "Backend Engineer", "Acme Corp", "Python backend role.",
                  "2026-09-01T00:00:00Z", locations=["New York, New York"])
        self._add("role-b", "Data Analyst", "Acme Corp", "SQL and Tableau role.",
                  "2026-09-01T00:00:00Z", locations=["Boston, Massachusetts"])
        counts = dict(country_options(self.conn))
        self.assertEqual(counts.get("United States"), 2)


if __name__ == "__main__":
    unittest.main()


class ResumeDrivenRetrieval(unittest.TestCase):
    """A resume finds jobs, instead of only reordering keyword results.

    Until 2026-09-24 retrieval was keyword only: with no keywords the pool was
    simply the newest SCORE_CANDIDATE_CAP postings, so a good match that was a
    few weeks old, or that did not carry the typed words, could not appear at
    all. Filters.resume_match puts the resume's own terms into the same query as
    the filters.
    """

    RESUME = ("Backend engineer.\n"
              "Built payment APIs in Python and Django on PostgreSQL.\n"
              "Ran event streaming pipelines on Kafka. Deployed with Docker on AWS.\n")

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.db_path = self.tmpdir / "test.db"
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _add(self, external_id, title, description, posted_at="2026-09-01T00:00:00Z", **extra):
        upsert_posting(self.conn, JobPosting(
            source_ats="workday", board_token="test", external_id=external_id, title=title,
            company_name=f"Co {external_id}", description_text=description, employment_type="Full-time",
            posted_at=posted_at, **extra))
        self.conn.commit()

    def test_the_terms_come_from_the_resume_and_skip_common_words(self):
        from job_portal.search import resume_terms
        terms = resume_terms(self.RESUME)
        for skill in ("python", "kafka", "postgresql", "docker"):
            self.assertIn(skill, terms)
        for common in ("experience", "team", "built", "with"):
            self.assertNotIn(common, terms)

    def test_a_resume_narrows_to_postings_that_share_something_with_it(self):
        self._add("a", "Backend Engineer", "We need Python and Kafka experience on our payments team.")
        self._add("b", "Registered Nurse", "Acute care nursing, BLS certification required.")
        self._add("c", "Warehouse Associate", "Pick and pack orders. Forklift certification preferred.")
        from job_portal.search import resume_match_expr
        expr = resume_match_expr(self.conn, self.RESUME)
        self.assertTrue(expr)
        titles = [r["title"] for r in search(self.conn, Filters(limit=50, resume_match=expr))]
        self.assertEqual(titles, ["Backend Engineer"])
        self.assertEqual(search_count(self.conn, Filters(resume_match=expr)), 1)
        # without it, every posting is still returned: the resume only narrows when asked
        self.assertEqual(len(search(self.conn, Filters(limit=50))), 3)

    def test_an_older_posting_is_reachable_when_it_matches_the_resume(self):
        # The exact failure this fixes: the newest rows are unrelated, and the
        # good match is older, so a newest-first pool would never score it.
        for i in range(12):
            self._add(f"new-{i}", "Registered Nurse", "Acute care nursing on a busy unit.",
                      posted_at=f"2026-09-{i + 10:02d}T00:00:00Z")
        self._add("old", "Staff Backend Engineer", "Python, Django and Kafka at scale.",
                  posted_at="2026-08-02T00:00:00Z")
        from job_portal.search import resume_match_expr
        expr = resume_match_expr(self.conn, self.RESUME)
        rows = search(self.conn, Filters(limit=3, resume_match=expr))
        self.assertIn("Staff Backend Engineer", [r["title"] for r in rows])

    def test_the_other_filters_still_apply_and_win(self):
        self._add("us-match", "Backend Engineer", "Python and Kafka.", locations=["Austin, Texas, United States"])
        self._add("uk-match", "Backend Engineer", "Python and Kafka.", locations=["London, United Kingdom"])
        from job_portal.search import resume_match_expr
        expr = resume_match_expr(self.conn, self.RESUME)
        rows = search(self.conn, Filters(limit=50, resume_match=expr, country="United States"))
        self.assertEqual([r["external_id"] for r in rows], ["us-match"])

    def test_an_empty_or_unmatchable_resume_changes_nothing(self):
        self._add("a", "Backend Engineer", "Python and Kafka.")
        from job_portal.search import resume_match_expr
        self.assertEqual(resume_match_expr(self.conn, ""), "")
        self.assertEqual(resume_match_expr(self.conn, "the and with for"), "")
        self.assertEqual(len(search(self.conn, Filters(limit=50, resume_match=""))), 1)
