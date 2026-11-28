"""Fit engine v2 unit tests: requirement classification, years parsing, distinctive
evidence, job families and seniority, fit aware ranking, verdict rules, and the
validation of verification corrections.

    PYTHONPATH=. ./venv/bin/python -m unittest discover -s job_portal/matching/tests
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from job_portal.matching import classify, engine_v2, evidence, families, rerank
from job_portal.matching.requirements import Requirement

BACKEND_RESUME = """Dana Rivera
Backend engineer building payment APIs.
Software Engineer at Payco (2019-01 to 2025-06)
- Built payment APIs in Python and Django on PostgreSQL.
- Ran event streaming pipelines on Kafka for ledger updates.
- Deployed services on AWS with Docker and Terraform.
Skills (languages): Python, SQL, Go
Skills (tools): PostgreSQL, Docker, AWS, Kafka
Education: BS in Computer Science, UT Austin
"""

BACKEND_JD = """Requirements
- 3+ years of experience building backend services in Python
- Experience with PostgreSQL
- Experience with event streaming such as Kafka

Responsibilities
- Collaborate with product managers on the roadmap
- Manage day-to-day relationships with partner teams
"""

NURSE_JD = """Requirements
- Active RN license required
- 2+ years of acute care nursing experience
- BLS certification required

Responsibilities
- Provide patient care on a busy unit
"""


def req(text, importance="explicit_required", hint=None, constraints=None):
    return Requirement(id="1", text=text, importance=importance, alternatives=[], constraints=constraints or {},
                       source_hint=hint)


class Years(unittest.TestCase):
    def test_only_an_explicit_experience_context_counts(self):
        cases = {
            "5+ years of experience with Python": 5,
            "At least 3 years building distributed systems": 3,
            "7 years in product management": 7,
            "3-5 years of professional experience": 3,
            "8 to 10 years of relevant experience": 8,
            "2 yrs exp in retail": 2,
            "Must be 18 years of age or older": None,
            "Founded 25 years ago, we are a leader": None,
            "Our company has been in business for 40 years of growth": None,
            "A 3 year plan for the platform": None,
            "Within 2 years you will lead the team": None,
            "Python experience": None,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(classify.years_required(text), want)

    def test_years_states(self):
        idx = evidence.build_index(resume_text=BACKEND_RESUME)
        state = engine_v2.assess(BACKEND_RESUME, "Requirements\n- 3+ years of experience with Python\n"
                                 "- 12+ years of experience with Python\n- 3+ years of experience in underwater welding\n",
                                 "Backend Engineer")
        by_text = {r["text"]: r for r in state["rows"]}
        self.assertGreater(idx["professional_years"], 5)
        self.assertIn(by_text["3+ years of experience with Python"]["years_state"], ("explicitly_met", "inferred_met"))
        self.assertEqual(by_text["12+ years of experience with Python"]["years_state"], "not_met")
        self.assertIn(by_text["3+ years of experience in underwater welding"]["years_state"], ("uncertain", "not_met"))


class Classification(unittest.TestCase):
    def test_categories(self):
        cases = [
            (req("Must be authorized to work in the US without sponsorship"), "legal_work_auth"),
            (req("Active TS/SCI security clearance required"), "certification_clearance"),
            (req("Able to lift up to 50 pounds"), "hard_eligibility"),
            (req("5+ years of experience with Python"), "experience"),
            (req("Experience with Kubernetes", importance="preferred"), "preferred_skill"),
            (req("Collaborate with product managers", importance="core_responsibility", hint="responsibility"),
             "responsibility"),
            (req("We offer 401(k) matching and unlimited PTO", importance="unclear"), "benefit"),
            (req("Acme is a leading provider of payment software"), "company_description"),
        ]
        for r, want in cases:
            with self.subTest(text=r.text):
                self.assertEqual(classify.classify(r), want)

    def test_responsibilities_are_never_blocking_and_company_copy_never_scores(self):
        state = engine_v2.assess(BACKEND_RESUME, "Acme is a leading provider of payments.\n\n" + BACKEND_JD, "Backend Engineer")
        for r in state["rows"]:
            if r["category"] == "responsibility":
                self.assertFalse(r["blocking"], r["text"])
            if r["category"] in classify.EXCLUDED:
                self.assertEqual(r["status"], "excluded", r["text"])


class DistinctiveEvidence(unittest.TestCase):
    def test_the_frequency_table_ships_and_loads(self):
        self.assertTrue(evidence._DF_PATH.exists(), evidence._DF_PATH)
        self.assertGreater(len(evidence._df()), 500)

    def test_common_words_are_not_distinctive(self):
        for w in ("experience", "team", "manage", "work", "strong", "communication", "business"):
            with self.subTest(word=w):
                self.assertFalse(evidence.is_distinctive(w))
        for w in ("kafka", "postgresql", "terraform"):
            with self.subTest(word=w):
                self.assertTrue(evidence.is_distinctive(w))

    def test_a_shared_common_word_is_not_evidence(self):
        idx = evidence.build_index(resume_text=BACKEND_RESUME)
        m = evidence.match(idx, "Manage day-to-day relationships with partner teams")
        self.assertIn(m["status"], ("not_shown", "weak"))
        self.assertEqual(evidence.match(idx, "Experience with Kafka")["status"], "supported")

    def test_one_distinctive_word_in_a_long_requirement_is_not_support(self):
        idx = evidence.build_index(resume_text=BACKEND_RESUME)
        m = evidence.match(idx, "Experience designing analog circuits for RF front ends in Python test rigs")
        self.assertNotEqual(m["status"], "supported")


class FamiliesAndSeniority(unittest.TestCase):
    def test_family_of_title(self):
        cases = {"Senior Backend Engineer": "backend_engineering", "Registered Nurse": "healthcare_clinical",
                 "Staff Accountant": "finance_accounting", "Product Designer": "design"}
        for title, fam in cases.items():
            with self.subTest(title=title):
                got = families.family_of_title(title)
                self.assertTrue(got == fam or families.group(got) == families.group(fam), (title, got))

    def test_compatibility_and_mismatch(self):
        cand = {"backend_engineering", "software_engineering"}
        self.assertEqual(families.compatibility("backend_engineering", cand), 1.0)
        self.assertTrue(families.clear_profession_mismatch("healthcare_clinical", cand))
        self.assertFalse(families.clear_profession_mismatch("backend_engineering", cand))

    def test_staff_outside_tech_is_not_a_seniority_title(self):
        self.assertEqual(families.job_level("Staff Accountant"), "mid")
        self.assertIn(families.job_level("Staff Software Engineer"), ("staff", "lead"))

    def test_seniority_gap_uses_years_and_the_latest_title(self):
        self.assertGreaterEqual(families.seniority_gap("Principal Engineer", 3, ["Software Engineer"]), 2)
        self.assertLessEqual(families.seniority_gap("Software Engineer", 5, ["Software Engineer"]), 1)


class FitAwareRanking(unittest.TestCase):
    def item(self, title, sim):
        return SimpleNamespace(row={"title": title, "work_auth": 0, "workplace_type": None}, similarity=sim, score=0, band="")

    def test_an_unrelated_profession_sinks_but_stays_visible(self):
        items = [self.item("Registered Nurse", 1.0), self.item("Product Designer", 0.95), self.item("Backend Engineer", 0.7)]
        out = rerank.rerank(items, BACKEND_RESUME)
        self.assertEqual(out[0].row["title"], "Backend Engineer")
        self.assertEqual(len(out), 3)
        self.assertEqual({it.row["title"] for it in out[1:]}, {"Registered Nurse", "Product Designer"})
        self.assertLess(out[1].score, 50)


class Verdicts(unittest.TestCase):
    def test_a_matching_role_is_not_blocked_by_its_duties(self):
        state = engine_v2.assess(BACKEND_RESUME, BACKEND_JD, "Backend Engineer")
        self.assertIn(state["preliminary"]["verdict"], ("good_fit", "stretch"))
        self.assertFalse([c for c in state["conflicts"] if c["verified"]])

    def test_not_fit_needs_a_verified_conflict(self):
        state = engine_v2.assess(BACKEND_RESUME, NURSE_JD, "Registered Nurse")
        self.assertTrue(any(c["type"] == "profession_mismatch" for c in state["conflicts"]))
        self.assertFalse(any(c["verified"] for c in state["conflicts"] if c["type"] == "profession_mismatch"))
        confirmed = engine_v2.merge_verification(state, {"family_ok": False})
        self.assertEqual(confirmed["final"]["verdict"], "not_fit")
        refuted = engine_v2.merge_verification(state, {"family_ok": True, "conflicts": [
            {"type": "missing_required_credential", "id": "", "confirmed": False}]})
        self.assertNotEqual(refuted["final"]["verdict"], "not_fit")

    def test_verification_can_move_the_verdict_either_way(self):
        state = engine_v2.assess(BACKEND_RESUME, BACKEND_JD, "Backend Engineer")
        scored = [r for r in state["rows"] if r["category"] in ("required_skill", "experience") and r["status"] == "supported"]
        down = engine_v2.merge_verification(state, {"changes": [{"id": r["id"], "status": "not_shown", "ev": []} for r in scored]})
        self.assertLess(down["final"]["score"], state["preliminary"]["score"])
        self.assertNotEqual(down["final"]["verdict"], "good_fit")


class MergeValidation(unittest.TestCase):
    def setUp(self):
        self.state = engine_v2.assess(BACKEND_RESUME, BACKEND_JD.replace("Requirements\n", "Requirements\n- Experience with Snowflake\n"), "Backend Engineer")
        self.work = next(it["id"] for it in self.state["index"]["items"] if it["kind"] == "W")
        self.gap = next(r for r in self.state["rows"] if r["status"] == "not_shown" and r["category"] == "required_skill")

    def rejected(self, change):
        return engine_v2.merge_verification(self.state, {"changes": [change]})["verification"]["rejected"]

    def test_unknown_ids_statuses_and_evidence_are_rejected(self):
        self.assertTrue(self.rejected({"id": "999", "status": "supported", "ev": [self.work]}))
        self.assertTrue(self.rejected({"id": self.gap["id"], "status": "excellent", "ev": [self.work]}))
        self.assertTrue(self.rejected({"id": self.gap["id"], "status": "supported", "ev": ["W999"]}))
        self.assertTrue(self.rejected({"id": self.gap["id"], "status": "supported", "ev": []}))
        self.assertEqual(self.rejected({"id": self.gap["id"], "status": "supported", "ev": [self.work]}), [])

    def test_a_preference_is_not_evidence_of_a_skill(self):
        state = engine_v2.assess(BACKEND_RESUME, BACKEND_JD.replace("Requirements\n", "Requirements\n- Experience with Snowflake\n"), "Backend Engineer",
                                 preferences={"remote_preference": "remote only"})
        pref = next((it["id"] for it in state["index"]["items"] if it["kind"] == "P"), None)
        self.assertIsNotNone(pref)
        gap = next(r for r in state["rows"] if r["status"] == "not_shown" and r["category"] == "required_skill")
        out = engine_v2.merge_verification(state, {"changes": [{"id": gap["id"], "status": "supported", "ev": [pref]}]})
        self.assertEqual(out["verification"]["rejected"][0]["why"], "a preference is not evidence of a skill")

    def test_years_not_shown_by_the_evidence_cap_a_raise_at_partial(self):
        state = engine_v2.assess(BACKEND_RESUME, "Requirements\n- 15+ years of experience with Kafka\n", "Backend Engineer")
        row = next(r for r in state["rows"] if r["category"] == "experience")
        out = engine_v2.merge_verification(state, {"changes": [{"id": row["id"], "status": "supported", "ev": [self.work]}]})
        self.assertEqual(next(r for r in out["rows"] if r["id"] == row["id"])["status"], "partial")


class Credentials(unittest.TestCase):
    NURSE = ("Registered Nurse at County Hospital (2020-06 to 2025-07)\n"
             "Cared for 5 to 6 patients per shift on a medical surgical unit.\n"
             "Certification: Registered Nurse (RN) license, Ohio\nCertification: BLS\n")

    def test_licences_are_credentials_and_a_drivers_licence_is_eligibility(self):
        cases = {"Valid CDL Class A license required": "certification_clearance",
                 "Journeyman electrician license required": "certification_clearance",
                 "DEA registration required": "certification_clearance",
                 "Must have a valid driver's license": "hard_eligibility",
                 "Experience with SOC 2 certification audits": "required_skill"}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(classify.extract("Requirements\n- " + text + "\n")[0]["category"], want)

    def test_an_rn_licence_is_not_a_nurse_practitioner_licence(self):
        state = engine_v2.assess(self.NURSE, "Requirements\n- Active Nurse Practitioner license required\n"
                                 "- Active RN license in Ohio required\n- BLS certification required\n", "Nurse Practitioner")
        by = {r["text"]: r["status"] for r in state["rows"]}
        self.assertEqual(by["Active Nurse Practitioner license required"], "not_shown")
        self.assertEqual(by["Active RN license in Ohio required"], "supported")
        self.assertEqual(by["BLS certification required"], "supported")
        self.assertTrue(any(c["type"] == "missing_required_credential" for c in state["conflicts"]))

    def test_a_preferred_certification_never_blocks(self):
        state = engine_v2.assess(self.NURSE, "Requirements\n- Forklift certification preferred\n", "Warehouse Associate")
        self.assertFalse(any(r["blocking"] for r in state["rows"] if "Forklift" in r["text"]))


class Phrases(unittest.TestCase):
    def test_plurals_exact_terms_and_two_word_phrases(self):
        idx = evidence.build_index(resume_text="Marketing Manager at Cloud Tools (2020-02 to 2025-05)\n"
                                   "Managed a $600K annual paid search budget.\nBuilt nurture email programs in HubSpot.\n")
        self.assertEqual(evidence.match(idx, "Experience managing paid search budgets")["status"], "supported")
        self.assertEqual(evidence.match(idx, "Experience with HubSpot or Marketo", ["HubSpot", "Marketo"])["status"], "supported")
        self.assertEqual(evidence.singular("budgets"), "budget")
        self.assertEqual(evidence.singular("analysis"), "analysis")


class StudentRoles(unittest.TestCase):
    def test_an_intern_posting_is_not_a_good_fit_for_a_professional(self):
        state = engine_v2.assess(BACKEND_RESUME, BACKEND_JD, "Software Engineer Intern (Summer 2027)")
        self.assertTrue(any(c["type"] == "student_only_role" for c in state["conflicts"]))
        self.assertNotEqual(state["preliminary"]["verdict"], "good_fit")


class SoftConflicts(unittest.TestCase):
    def test_a_verified_experience_shortfall_caps_at_stretch_never_not_fit(self):
        state = engine_v2.assess(BACKEND_RESUME, "Requirements\n- 12+ years of experience building backend services in Python\n"
                                 "- Experience with PostgreSQL\n- Experience with Kafka\n", "Backend Engineer")
        self.assertTrue(any(c["type"] == "experience_far_below" for c in state["conflicts"]))
        out = engine_v2.merge_verification(state, {"conflicts": [{"type": "experience_far_below", "id": "", "confirmed": True}],
                                                   "family_ok": True, "seniority_ok": True})
        self.assertIn(out["final"]["verdict"], ("stretch", "needs_review"))
        soft = [c for c in out["final"]["conflicts"] if c.get("soft")]
        self.assertTrue(soft and soft[0]["verified"])


    def test_a_conflict_on_an_experience_line_is_soft_and_on_a_skill_line_is_rejected(self):
        state = engine_v2.assess(BACKEND_RESUME, "Requirements\n- 12+ years of experience building backend services in Python\n"
                                 "- Experience with PostgreSQL\n", "Backend Engineer")
        exp = next(r for r in state["rows"] if r["category"] == "experience")
        skill = next(r for r in state["rows"] if r["category"] == "required_skill")
        role = next(it["id"] for it in state["index"]["items"] if it["kind"] == "R")
        out = engine_v2.merge_verification(state, {"changes": [{"id": exp["id"], "status": "conflict", "ev": [role]},
                                                               {"id": skill["id"], "status": "conflict", "ev": [role]}],
                                                   "conflicts": [{"type": "experience_far_below", "id": "-", "confirmed": True}]})
        self.assertNotEqual(out["final"]["verdict"], "not_fit")
        self.assertEqual({c["type"] for c in out["conflicts"] if c["verified"]}, {"experience_far_below"})
        self.assertEqual([r["id"] for r in out["verification"]["rejected"]], [skill["id"]])


class StoredResults(unittest.TestCase):
    def test_a_result_verified_by_an_older_engine_is_asked_for_again(self):
        import sqlite3
        from pathlib import Path
        from job_portal.matching import bridge, persistence
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript((Path(__file__).resolve().parents[2] / "schema.sql").read_text())
        persistence.init_schema(conn)
        old = {**engine_v2.engine_versions(), "engine": "1.9"}
        bridge.store_enrichment(conn, "u", 7, "rv", "h7", "completed", payload={"engine": old, "final": {"verdict": "good_fit"}})
        bridge.store_enrichment(conn, "u", 8, "rv", "h8", "completed",
                                payload={"engine": engine_v2.engine_versions(), "final": {"verdict": "stretch"}})
        got = bridge.enrichment_for(conn, "u", "rv", {7: "h7", 8: "h8"})
        self.assertEqual(sorted(got), [8])


if __name__ == "__main__":
    unittest.main()


class LabelReview(unittest.TestCase):
    """The evaluation set can say honestly how much of it a person has checked."""

    def _copy(self):
        import json, tempfile
        from pathlib import Path
        from job_portal.matching import review
        data = review.load()
        path = Path(tempfile.mkdtemp()) / "dataset.json"
        path.write_text(json.dumps(data))
        return review, path

    def test_a_fresh_set_admits_that_nothing_is_reviewed(self):
        review, path = self._copy()
        data = review.load(path)
        self.assertEqual(review.counts(data)["reviewed"], 0)
        self.assertIn("no label has been reviewed", review.status_line(data))
        self.assertEqual(review.refresh_status(data)["label_status"], "authored_pending_human_review")

    def test_recording_a_decision_keeps_who_when_and_whether_it_changed(self):
        review, path = self._copy()
        data = review.load(path)
        pair = data["pairs"][0]
        was = pair["expected"]["verdict"]
        other = next(v for v in review.VERDICTS if v != was)
        review.record(pair, "A Reviewer", other, [other, was], "changed my mind")
        self.assertEqual(pair["expected"]["verdict"], other)
        self.assertEqual(pair["review"]["by"], "A Reviewer")
        self.assertTrue(pair["review"]["changed"])
        self.assertEqual(pair["review"]["was"], was)
        review.record(data["pairs"][1], "A Reviewer", data["pairs"][1]["expected"]["verdict"], [])
        self.assertFalse(data["pairs"][1]["review"]["changed"])          # accepting is not a change
        c = review.counts(review.refresh_status(data))
        self.assertEqual((c["reviewed"], c["changed"]), (2, 1))
        self.assertTrue(data["label_status"].startswith("partially_human_reviewed_2_of_"))
        review.save(data, path)
        self.assertEqual(review.load(path)["pairs"][0]["review"]["by"], "A Reviewer")

    def test_a_fully_reviewed_set_says_so(self):
        review, path = self._copy()
        data = review.load(path)
        for pair in data["pairs"]:
            review.record(pair, "A Reviewer", pair["expected"]["verdict"], [])
        self.assertEqual(review.refresh_status(data)["label_status"], "human_reviewed")
        self.assertIn("46 of 46", review.status_line(data))
