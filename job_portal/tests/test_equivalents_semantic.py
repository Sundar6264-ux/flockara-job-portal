"""Different words for the same thing (owner request, 2026-09-26): equivalents
widen a typed search and line up resume and posting terms for scoring, and
similar job titles by meaning add labelled candidates. The sentence model is
faked here (fixed vectors), so the tests need no download and no CPU.

    ./venv/bin/python -m unittest job_portal.tests.test_equivalents_semantic
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np

from job_portal import db, equivalents, search as S, semantic, textmatch
from job_portal.models import JobPosting
from job_portal.store import upsert_posting

DESC = "We build payment systems and own reliability end to end. " * 8


class Equivalents(unittest.TestCase):
    def test_a_typed_word_also_finds_what_means_the_same(self):
        expr = textmatch.fts_query(textmatch.expand(textmatch.parse("backend engineer")))
        for w in ('"developer"', '"back end"', '"server side"'):
            self.assertIn(w, expr)
        self.assertIn('"kubernetes"', textmatch.fts_query(textmatch.expand(textmatch.parse("k8s"))))

    def test_quotes_stay_exact_and_common_words_are_never_added(self):
        self.assertEqual(textmatch.fts_query(textmatch.expand(textmatch.parse('"backend engineer"'))), '("backend engineer")')
        widened = {x for v in equivalents.search_index().values() for x in v}
        for word in ("go", "shell", "rest", "spring", "express", "node", "git"):
            self.assertNotIn(word, widened, word)

    def test_two_words_that_name_one_thing_are_recognised(self):
        expr = textmatch.fts_query(textmatch.expand(textmatch.parse("machine learning python")))
        self.assertTrue(expr.startswith('("machine learning" OR ("ml"'), expr)

    def test_scoring_sees_one_term_for_one_meaning(self):
        a = S.term_counts("Server-side engineer: Kubernetes, Amazon Web Services, reactjs")
        b = S.term_counts("Backend developer: k8s, AWS, React")
        for term in ("backend", "kubernetes", "aws", "react"):
            self.assertIn(term, a); self.assertIn(term, b)


class PageCap(unittest.TestCase):
    def test_similar_only_results_are_capped_best_first(self):
        items = list(range(100))                       # 100 results, ranked
        similar = set(range(0, 100, 2))                # half of them only by similar title
        kept = S.cap_similar(items, similar, key=lambda i: i)
        self.assertEqual(len([i for i in kept if i in similar]), 25)     # a quarter of 100
        self.assertEqual([i for i in kept if i in similar], list(range(0, 50, 2)))   # the best ranked
        self.assertEqual(len([i for i in kept if i not in similar]), 50)  # keyword matches untouched
        self.assertEqual(len(S.cap_similar(list(range(8)), set(range(8)), key=lambda i: i)), 8)  # minimum 10


class _Store(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.init_db(self.tmp / "t.db")
        self.conn = db.connect(self.tmp / "t.db")
        for i, title in enumerate(["Backend Engineer", "Back-end Developer", "Cloud Infrastructure Engineer",
                                   "Head Chef", "Cloud Protection Engineer"]):
            upsert_posting(self.conn, JobPosting(source_ats="greenhouse", board_token="acme", external_id=str(i),
                                                 title=title, company_name="Acme", description_text=DESC,
                                                 posted_at="2026-09-20T00:00:00Z"))
        self.conn.commit()
        from job_portal import fts
        if hasattr(fts, "rebuild"):
            fts.rebuild(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def titles(self, f):
        return sorted(r["title"] for r in S.search(self.conn, f, limit=50))


class SearchWithEquivalents(_Store):
    def test_backend_engineer_finds_back_end_developer(self):
        self.assertEqual(self.titles(S.Filters(query="backend engineer", title_only=True)),
                         ["Back-end Developer", "Backend Engineer"])


class SimilarTitles(_Store):
    """Fixed vectors stand in for the model: "cloud security" is close to the two
    cloud titles and far from the chef."""

    VECS = {"cloud security": [1, 0, 0], "cloud infrastructure engineer": [0.9, 0.3, 0],
            "cloud protection engineer": [0.95, 0.1, 0], "backend engineer": [0, 1, 0],
            "back-end developer": [0, 0.97, 0.2], "head chef": [0, 0, 1]}

    def setUp(self):
        super().setUp()
        self._orig = (semantic._get_model, semantic.available, semantic._matrix, semantic._loaded_at)
        vec = lambda t: np.asarray(self.VECS[t], dtype=np.float32) / np.linalg.norm(self.VECS[t])  # noqa: E731

        class Model:
            def embed(self, texts, batch_size=128):
                return [np.pad(vec(t), (0, semantic.DIM - 3)) for t in texts]

            def query_embed(self, text):
                return iter([np.pad(vec(text), (0, semantic.DIM - 3))])

        semantic._get_model = lambda: Model()
        semantic.available = lambda: True
        semantic._matrix, semantic._loaded_at = None, 0.0
        semantic.build(self.conn)

    def tearDown(self):
        semantic._get_model, semantic.available, semantic._matrix, semantic._loaded_at = self._orig
        super().tearDown()

    def test_the_index_holds_one_vector_per_distinct_title(self):
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM title_vec").fetchone()[0], 5)
        self.assertEqual(semantic.build(self.conn)["embedded"], 0)            # incremental

    def test_similar_titles_widen_the_match_and_are_labelled(self):
        sim = semantic.similar_titles(self.conn, "cloud security", floor=0.65)
        self.assertEqual(set(sim), {"cloud infrastructure engineer", "cloud protection engineer"})
        f = S.Filters(query="cloud security", title_only=True)
        self.assertEqual(self.titles(f), [])                                     # keywords alone: nothing
        wide = replace(f, similar_titles=tuple(sim))
        self.assertEqual(self.titles(wide), ["Cloud Infrastructure Engineer", "Cloud Protection Engineer"])
        ids = [r["id"] for r in S.search(self.conn, wide, limit=50)]
        self.assertEqual(len(S.similar_only(self.conn, f, ids, set(sim))), 2)

    def test_filters_still_apply_to_similar_titles(self):
        sim = semantic.similar_titles(self.conn, "cloud security", floor=0.65)
        f = S.Filters(query="cloud security", title_only=True, exclude="infrastructure", similar_titles=tuple(sim))
        self.assertEqual(self.titles(f), ["Cloud Protection Engineer"])

    def test_a_keyword_match_is_not_labelled_similar(self):
        sim = semantic.similar_titles(self.conn, "backend engineer", floor=0.65)
        f = S.Filters(query="backend engineer", title_only=True)
        ids = [r["id"] for r in S.search(self.conn, replace(f, similar_titles=tuple(sim)), limit=50)]
        self.assertEqual(S.similar_only(self.conn, f, ids, set(sim)), set())

    def test_titles_indexed_later_are_picked_up_without_a_restart(self):
        self.assertNotIn("cloud reliability engineer", semantic.similar_titles(self.conn, "cloud security", floor=0.0))
        self.VECS["cloud reliability engineer"] = [0.99, 0.05, 0]
        upsert_posting(self.conn, JobPosting(source_ats="greenhouse", board_token="acme", external_id="new",
                                             title="Cloud Reliability Engineer", company_name="Acme", description_text=DESC,
                                             posted_at="2026-09-20T00:00:00Z"))
        self.conn.commit()
        semantic.build(self.conn)
        orig = semantic._CHECK_SECONDS
        semantic._CHECK_SECONDS = 0
        try:
            self.assertIn("cloud reliability engineer", semantic.similar_titles(self.conn, "cloud security", floor=0.65))
        finally:
            semantic._CHECK_SECONDS = orig

    def test_a_different_profession_or_level_never_counts_as_similar(self):
        # the fit engine's own family and level rules, with a similarity that would pass
        ok = semantic._family_ok
        self.assertTrue(ok("machine learning engineer", "AI Engineer", 0.70, 0.65))        # same family
        self.assertFalse(ok("backend engineer", "Staff Frontend Engineer", 0.78, 0.65))   # sibling, only "engineer" shared
        self.assertFalse(ok("software engineer intern", "Civil Engineer Intern", 0.79, 0.65))  # other profession
        self.assertFalse(ok("software engineer intern", "Principal Software Engineer", 0.9, 0.65))  # level too far
        self.assertTrue(ok("software engineer intern", "Junior Software Engineer", 0.8, 0.65))     # one level away
        self.assertFalse(ok("software engineer intern", "Campus Administrative Intern", 0.8, 0.65))  # shares only "intern"

    def test_nothing_changes_when_the_model_is_missing(self):
        semantic.available = lambda: False
        self.assertEqual(semantic.similar_titles(self.conn, "cloud security"), [])


if __name__ == "__main__":
    unittest.main()
