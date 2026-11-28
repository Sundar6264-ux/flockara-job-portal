"""The Fit check tab on engine v2: one operation from enqueue to rendered view.

The worker's assessment is run inline (no thread) against an in memory database,
so this covers the real worker code path, the cache, the clarification questions
and the view the template renders, including a legacy v1 row.

    PYTHONPATH=. ./venv/bin/python -m unittest discover -s job_portal/matching/tests
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path

from job_portal.matching import engine_v2, evidence, persistence, questions, service, worker
from job_portal.matching.tests.test_engine_v2 import BACKEND_JD, BACKEND_RESUME, NURSE_JD

SCHEMA = Path(__file__).resolve().parents[2] / "schema.sql"


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    persistence.init_schema(conn)
    return conn


class Base(unittest.TestCase):
    JD = BACKEND_JD
    TITLE = "Backend Engineer"

    def setUp(self):
        self.conn = _db()
        self.conn.execute(
            "INSERT INTO postings (id, source_ats, board_token, external_id, title, description_text, company_name, "
            "first_seen_at, last_seen_at, content_hash, status, apply_url) VALUES (5, 'greenhouse', 'a', 'x', ?, ?, "
            "'Payco', 'x', 'x', 'ph5', 'open', 'https://x.example/j')", (self.TITLE, self.JD))
        persistence.snapshot_upsert(self.conn, {
            "posting_id": 5, "title": self.TITLE, "company_name": "Payco", "locations": "[]", "workplace_type": None,
            "employment_type": None, "apply_url": "https://x.example/j", "canonical_url": None,
            "content_hash": "ph5", "posted_at": None, "source_ats": "greenhouse", "indexed_at": "2026-09-23T00:00:00Z"})
        persistence.fts_upsert(self.conn, 5, self.TITLE, "Payco", self.JD)
        self.conn.commit()

    def assess(self, resume=BACKEND_RESUME, addendum=""):
        op_id, _ = service.start_assessment(self.conn, owner_slug="u1", resume_text=resume, posting_id=5,
                                            addendum=addendum)
        row = persistence.get_operation(self.conn, op_id)
        self.conn.execute("UPDATE fit_operations SET status = 'assessing' WHERE id = ?", (op_id,))
        self.conn.commit()
        worker.FitWorker.__dict__["_assess"](_FakeWorker(), self.conn, persistence.get_operation(self.conn, op_id))
        return service.get_operation_view(self.conn, "u1", op_id, row["resume_version"])


class _FakeWorker:
    """Only _assess is exercised; it touches nothing else on the worker."""


class TheAssessment(Base):
    def test_an_operation_is_assessed_by_engine_v2_and_renders_the_same_verdict_as_a_chip(self):
        view = self.assess()
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["engine"], "v2")
        self.assertIn(view["verdict"], engine_v2.VERDICTS)
        self.assertEqual(view["verdict"], view["final"]["verdict"])
        self.assertTrue(view["rationale"])
        row = persistence.get_operation(self.conn, view["id"])
        self.assertEqual(row["assessor"], "engine_v2")
        self.assertEqual((row["policy_version"], row["schema_version"], row["rule_version"]),
                         (engine_v2.ENGINE_VERSION, engine_v2.CANONICAL_SCHEMA_VERSION, evidence.EVIDENCE_INDEX_VERSION))

    def test_the_matrix_shows_every_scorable_requirement_with_its_evidence(self):
        view = self.assess()
        texts = {r["text"]: r for r in view["matrix"]}
        kafka = next(r for t, r in texts.items() if "Kafka" in t)
        self.assertEqual(kafka["status"], "supported")
        self.assertTrue(kafka["resume_evidence"])
        for e in kafka["resume_evidence"]:
            self.assertIn(e.split(".")[0][:30], BACKEND_RESUME)          # quoted from the resume itself
        duty = next(r for t, r in texts.items() if "Collaborate with product managers" in t)
        self.assertIn("not blocking", duty["constraint_tags"])
        self.assertFalse(any(r["status"] == "excluded" for r in view["matrix"]))

    def test_a_second_run_of_the_same_pair_comes_from_the_cache(self):
        self.assess()
        n = self.conn.execute("SELECT COUNT(*) FROM fit_assessment_cache").fetchone()[0]
        self.assertEqual(n, 1)
        view = self.assess()                                            # same resume, same posting
        self.assertEqual(view["status"], "completed")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fit_assessment_cache").fetchone()[0], 1)


class Questions(Base):
    JD = BACKEND_JD + "- Active AWS Solutions Architect certification required\n- 12+ years of experience with Go\n"

    def test_unsettled_requirements_become_questions_not_verdicts(self):
        view = self.assess()
        qs = view["clarification_questions"]
        self.assertTrue(qs)
        self.assertLessEqual(len(qs), questions.MAX_QUESTIONS)
        self.assertTrue(any("certification" in q.lower() for q in qs))
        self.assertTrue(any("12+ years" in q or "How many years" in q for q in qs))
        asked = {r["text"] for r in view["matrix"] if r["clarification_question"]}
        self.assertTrue(asked)
        for r in view["matrix"]:
            if r["status"] == "supported":
                self.assertIsNone(r["clarification_question"])

    def test_answers_are_folded_into_a_fresh_assessment_without_touching_the_resume(self):
        first = self.assess()
        new_id, _ = service.submit_clarification(
            self.conn, owner_slug="u1", op_id=first["id"],
            answers=[("Do you hold this, and is it current: \"Active AWS Solutions Architect certification required\"?",
                      "Yes, AWS Solutions Architect Associate, renewed 2025.")])
        self.conn.execute("UPDATE fit_operations SET status = 'assessing' WHERE id = ?", (new_id,))
        self.conn.commit()
        worker.FitWorker.__dict__["_assess"](_FakeWorker(), self.conn, persistence.get_operation(self.conn, new_id))
        view = service.get_operation_view(self.conn, "u1", new_id, "")
        self.assertTrue(view["has_addendum"])
        self.assertEqual(view["status"], "completed")
        row = persistence.get_operation(self.conn, new_id)
        self.assertEqual(row["resume_text"], BACKEND_RESUME.strip())     # the resume itself is untouched
        self.assertIn("AWS Solutions Architect Associate", row["resume_addendum"])
        aws = next(r for r in view["matrix"] if "AWS Solutions Architect" in r["text"])
        self.assertNotEqual(aws["status"], "not_shown")                  # the answer counted


class ProfessionMismatch(Base):
    JD = NURSE_JD
    TITLE = "Registered Nurse"

    def test_a_clearly_unrelated_posting_is_not_fit_only_as_a_preliminary_read(self):
        view = self.assess()
        self.assertEqual(view["verdict"], "not_fit")
        self.assertFalse(view["verified"])
        self.assertTrue(any(not c["verified"] for c in view["final"]["conflicts"]))


class LegacyRows(Base):
    def test_an_operation_assessed_by_v1_still_renders(self):
        op_id, _ = service.start_assessment(self.conn, owner_slug="u1", resume_text=BACKEND_RESUME, posting_id=5)
        legacy = {"requirements": [{"id": "1", "text": "Experience with Kafka", "importance": "explicit_required",
                                    "constraints": {}}],
                  "assessments": [{"requirement_id": "1", "status": "supported", "resume_evidence": ["Ran Kafka."],
                                   "explanation": "shown", "clarification_question": None}],
                  "clarification_questions": [], "verdict": "stretch", "rationale": "Legacy row."}
        self.conn.execute("UPDATE fit_operations SET assessor='rule', status='completed', verdict='stretch', "
                          "rationale='Legacy row.', result_json=? WHERE id=?", (json.dumps(legacy), op_id))
        self.conn.commit()
        view = service.get_operation_view(self.conn, "u1", op_id, "")
        self.assertEqual(view["engine"], "v1")
        self.assertIsNone(view["final"])
        self.assertEqual(view["matrix"][0]["status"], "supported")
        self.assertEqual(view["verdict"], "stretch")


if __name__ == "__main__":
    unittest.main()
