"""Shared fit intelligence: normalization, the canonical candidate profile, the
canonical fit shape, the AI review merge rules, and the display cache.

    ./venv/bin/python -m unittest discover -s job_portal/matching/tests

No network, no model. The database tests use an in-memory SQLite with the
real `postings` schema plus the fit_* tables.
"""

from __future__ import annotations

import sqlite3
import unittest
from datetime import date
from pathlib import Path

from job_portal.matching import assessment, bridge, canonical, engine_v2, normalize, persistence, profile

PARSER_RESUME = {
    "contact": {"name": "Dana Rivera", "email": "d@example.com", "phone": "", "location": "Austin, TX",
                "linkedin": "", "github": "", "website": ""},
    "summary": "Backend engineer focused on payments.",
    "skills": {"languages": ["Python", "Golang", "SQL"], "tools": ["React.js", "Postgres", "k8s", "Terraform", "Zorblax"],
               "other": ["Agile"]},
    "experience": [
        {"company": "Payco", "title": "Sr. Software Engineer", "location": "Remote", "start_date": "2021-03",
         "end_date": "Present", "bullets": ["Built payment APIs in Python and Django on PostgreSQL.",
                                            "Ran services on Kubernetes with Terraform."]},
        {"company": "Shopz", "title": "Software Engineer", "location": "Austin", "start_date": "June 2018",
         "end_date": "Feb 2021", "bullets": ["Wrote Go services for checkout."]},
        {"company": "Oddjob", "title": "Intern", "location": "", "start_date": "", "end_date": "",
         "bullets": ["Helped."]},
    ],
    "education": [{"institution": "UT Austin", "degree": "BS", "field_of_study": "Computer Science",
                   "location": "", "start_date": "", "end_date": "2018"}],
    "certifications": [{"name": "AWS Certified Developer", "issuer": "Amazon", "date": "2022"}],
}

JSON_RESUME = {
    "basics": {"name": "Yash", "location": {"city": "Dallas", "region": "TX"}},
    "skills": [{"name": "Methodology", "keywords": ["Agile", "TDD"]}, {"name": "Languages", "keywords": ["Java", "C#"]}],
    "work": [{"name": "Bankly", "position": "Lead Developer", "startDate": "2019-01", "endDate": "2023-01",
              "highlights": ["Led a team building Spring Boot services."]}],
    "education": [{"institution": "SMU", "studyType": "MS", "area": "CS"}],
}

TODAY = date(2026, 9, 1)


class Normalization(unittest.TestCase):
    def test_skill_aliases_map_variants_to_one_name(self):
        for raw, canon in (("React.js", "react"), ("Postgres", "postgresql"), ("k8s", "kubernetes"),
                           ("Golang", "go"), ("Amazon Web Services", "aws"), ("Python (Django, Flask)", "python"),
                           (" Node.js ", "node.js"), ("CI/CD", "ci/cd")):
            self.assertEqual(normalize.normalize_skill(raw), canon, raw)

    def test_unknown_and_near_miss_skills_are_not_guessed(self):
        self.assertIsNone(normalize.normalize_skill("Zorblax"))
        self.assertEqual(normalize.normalize_skill("Java"), "java")          # never javascript
        self.assertIsNone(normalize.normalize_skill("Javaish"))

    def test_title_families_and_abbreviations(self):
        self.assertEqual(normalize.normalize_title("Sr. SWE"), "software engineer")
        self.assertEqual(normalize.normalize_title("Staff Backend Engineer"), "backend engineer")
        self.assertEqual(normalize.normalize_title("SRE II"), "site reliability engineer")
        self.assertEqual(normalize.normalize_title("Engineering Manager, Payments"), "engineering manager")
        self.assertEqual(normalize.normalize_title("Senior Data Engineer"), "data engineer")
        self.assertIsNone(normalize.normalize_title("Chef"))

    def test_seniority_terms(self):
        self.assertEqual(normalize.seniority_of_title("Sr. Software Engineer"), "senior")
        self.assertEqual(normalize.seniority_of_title("Staff Engineer"), "staff")
        self.assertEqual(normalize.seniority_of_title("VP of Engineering"), "executive")
        self.assertEqual(normalize.seniority_of_title("Engineering Manager"), "manager")
        self.assertIsNone(normalize.seniority_of_title("Product Manager"))       # a role name, not a level
        self.assertIsNone(normalize.seniority_of_title("Software Engineer"))

    def test_assessor_alias_table_is_the_shared_one_and_unchanged(self):
        self.assertIs(assessment.ALIASES, normalize.EXACT_TOKEN_EQUIVALENTS)
        self.assertEqual(normalize.EXACT_TOKEN_EQUIVALENTS["postgres"], {"postgresql"})
        self.assertNotIn("azure", normalize.EXACT_TOKEN_EQUIVALENTS.get("aws", set()))


class CandidateProfile(unittest.TestCase):
    def setUp(self):
        self.p = profile.build_profile(PARSER_RESUME, today=TODAY)

    def test_explicit_fields_are_copied_as_written(self):
        e = self.p["explicit"]
        self.assertEqual(e["name"], "Dana Rivera")
        self.assertEqual(e["location"], "Austin, TX")
        self.assertIn("Zorblax", e["skills"])
        self.assertEqual(e["titles"], ["Sr. Software Engineer", "Software Engineer", "Intern"])
        self.assertEqual(e["education"][0]["degree"], "BS")
        self.assertEqual(e["certifications"][0]["name"], "AWS Certified Developer")

    def test_inferred_fields_are_separate_and_carry_a_basis(self):
        inf = self.p["inferred"]
        names = {s["name"]: s for s in inf["normalized_skills"]}
        self.assertIn("postgresql", names)
        self.assertEqual(names["postgresql"]["basis"], "named in described work and listed in skills")
        self.assertEqual(names["react"]["basis"], "listed in skills")
        self.assertIsNone(names["react"]["years"])                   # listed only: no years invented
        self.assertIsNotNone(names["kubernetes"]["years"])            # named inside a dated role
        self.assertEqual(inf["unrecognized_skills"], ["Zorblax"])
        self.assertEqual(inf["seniority"]["level"], "senior")
        self.assertEqual(inf["seniority"]["source"], "title")
        self.assertEqual(inf["title_families"], ["software engineer"])
        self.assertIsNone(inf["normalized_titles"][2]["family"])         # "Intern" names no role family

    def test_experience_years_merge_ranges_and_do_not_count_undated_roles(self):
        inf = self.p["inferred"]
        # 2018-06 .. 2021-02 (33 months) plus 2021-03 .. 2026-09 (67 months) = 100 months
        self.assertEqual(inf["experience_months"], 100)
        self.assertEqual(inf["experience_years"], 8.3)
        self.assertIn("1 role(s) without parseable dates were not counted", inf["experience_basis"])

    def test_json_resume_shape_is_understood(self):
        p = profile.build_profile(JSON_RESUME, today=TODAY)
        self.assertEqual(p["explicit"]["location"], "Dallas, TX")
        self.assertEqual(p["explicit"]["titles"], ["Lead Developer"])
        self.assertEqual(p["inferred"]["seniority"]["level"], "lead")
        self.assertIn("spring boot", {s["name"] for s in p["inferred"]["normalized_skills"]})
        self.assertEqual(p["inferred"]["experience_months"], 49)       # months are counted inclusively, as LinkedIn does

    def test_seniority_from_years_only_when_no_title_states_one(self):
        r = {"experience": [{"title": "Software Engineer", "company": "A", "start_date": "2015-01", "end_date": "2022-01"}]}
        s = profile.build_profile(r, today=TODAY)["inferred"]["seniority"]
        self.assertEqual((s["level"], s["source"]), ("senior", "years"))
        s = profile.build_profile({"experience": [{"title": "Engineer", "company": "A"}]}, today=TODAY)["inferred"]["seniority"]
        self.assertIsNone(s["level"])

    def test_preferences_are_only_what_the_caller_supplied(self):
        self.assertEqual(self.p["preferences"], {})
        p = profile.build_profile(PARSER_RESUME, {"target_roles": ["Backend"], "work_authorization": "", "x": None})
        self.assertEqual(p["preferences"], {"target_roles": ["Backend"]})

    def test_version_changes_with_the_resume(self):
        other = {**PARSER_RESUME, "summary": "Changed."}
        self.assertNotEqual(profile.profile_version(PARSER_RESUME), profile.profile_version(other))
        self.assertEqual(profile.profile_version(PARSER_RESUME), self.p["profile_version"])

    def test_profile_text_keeps_resume_words_and_marks_skill_lists(self):
        t = profile.profile_text(PARSER_RESUME)
        self.assertIn("Built payment APIs in Python and Django on PostgreSQL.", t.splitlines())
        self.assertTrue(any(l.startswith("Skills (tools): ") for l in t.splitlines()))
        self.assertIn("Certification: AWS Certified Developer, Amazon", t)
        self.assertIn("Education: BS in Computer Science, UT Austin", t)


JOB = ("Requirements\nExperience with Python and Django is required.\nMust have experience with Kafka.\n\n"
       "Preferred qualifications\nExperience with Snowflake is a plus.\n")


class CanonicalFit(unittest.TestCase):
    def setUp(self):
        self.resume = profile.profile_text(PARSER_RESUME)
        self.result, self.rv, self.jh = canonical.assess(None, self.resume, JOB)
        self.fit = canonical.to_canonical(self.result, resume_version=self.rv, job_hash=self.jh, posting_id=7)

    def test_shape_and_sections(self):
        f = self.fit
        for key in ("schema", "schema_version", "engine", "resume_version", "job", "verdict", "rationale", "supported",
                    "transferable", "missing", "preferred_gaps", "hard_blockers", "clarifications", "counts",
                    "requirements", "ai"):
            self.assertIn(key, f)
        self.assertEqual(f["schema"], "flockara.canonical_fit")
        self.assertEqual(f["job"], {"content_hash": self.jh, "posting_id": 7})
        self.assertEqual(f["verdict"], "needs_clarification")          # Kafka is required and not shown
        self.assertEqual([r["text"] for r in f["supported"]], ["Experience with Python and Django is required."])
        self.assertEqual([r["text"] for r in f["missing"]], ["Must have experience with Kafka."])
        self.assertEqual([r["text"] for r in f["preferred_gaps"]], ["Experience with Snowflake is a plus."])
        self.assertTrue(f["supported"][0]["evidence"])
        self.assertTrue(any("Kafka" in c["question"] for c in f["clarifications"]))
        self.assertIsNone(f["ai"])

    def test_it_round_trips_through_json(self):
        import json
        self.assertEqual(json.loads(json.dumps(self.fit)), self.fit)

    def test_verdict_is_the_policy_verdict(self):
        self.assertEqual(self.fit["verdict"], self.result["verdict"])

    def kafka_id(self):
        return next(r["id"] for r in self.fit["requirements"] if "Kafka" in r["text"])

    def test_ai_can_resolve_a_requirement_only_with_a_real_quote(self):
        rid = self.kafka_id()
        merged, applied, rejected = canonical.apply_ai_overrides(
            self.result, [{"requirement_id": rid, "status": "transferable", "evidence": ["something never written"],
                           "reasoning": "event streaming"}], self.resume, JOB)
        self.assertEqual(applied, [])
        self.assertEqual(rejected[0]["why"], "no quote from the resume backs this")
        merged, applied, rejected = canonical.apply_ai_overrides(
            self.result, [{"requirement_id": rid, "status": "transferable",
                           "evidence": ["ran services on kubernetes with terraform."], "reasoning": "adjacent infra"}],
            self.resume, JOB)
        self.assertEqual(applied, [{"requirement_id": rid, "from": "not_demonstrated", "to": "transferable"}])
        row = next(a for a in merged["assessments"] if a["requirement_id"] == rid)
        self.assertEqual(row["resume_evidence"], ["Ran services on Kubernetes with Terraform."])   # the resume's own casing
        self.assertEqual((row["source"], row["rule_status"]), ("ai", "not_demonstrated"))
        self.assertEqual(merged["verdict"], "stretch")                  # re-decided by policy.decide

    def test_ai_cannot_assert_or_remove_hard_blockers_or_invent_ids(self):
        job = "Requirements\nMust currently hold an active PMP certification (non-negotiable).\n"
        resume = "Project manager.\nPMP certification, expired in 2019.\n"
        result, _rv, _jh = canonical.assess(None, resume, job)
        self.assertEqual(result["verdict"], "not_fit")
        merged, applied, rejected = canonical.apply_ai_overrides(
            result, [{"requirement_id": "1", "status": "supported", "evidence": ["PMP certification, expired in 2019."]},
                     {"requirement_id": "99", "status": "supported", "evidence": ["Project manager."]},
                     {"requirement_id": "1", "status": "contradicted"}], resume, job)
        self.assertEqual(applied, [])
        self.assertEqual(merged["verdict"], "not_fit")
        self.assertEqual(len(rejected), 3)

    def test_ai_may_lower_a_keyword_false_positive_without_a_quote(self):
        rid = next(r["id"] for r in self.fit["requirements"] if r["status"] == "supported")
        merged, applied, _ = canonical.apply_ai_overrides(
            self.result, [{"requirement_id": rid, "status": "not_demonstrated", "reasoning": "only a passing mention",
                           "clarification_question": "Have you shipped Django in production?"}], self.resume, JOB)
        self.assertEqual(applied[0]["to"], "not_demonstrated")
        row = next(a for a in merged["assessments"] if a["requirement_id"] == rid)
        self.assertEqual(row["resume_evidence"], [])
        self.assertEqual(row["clarification_question"], "Have you shipped Django in production?")


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema = (Path(__file__).resolve().parents[2] / "schema.sql").read_text()
    conn.executescript(schema)
    persistence.init_schema(conn)
    return conn


class CacheAndInvalidation(unittest.TestCase):
    def setUp(self):
        self.conn = _db()
        self.resume = profile.profile_text(PARSER_RESUME)

    def test_second_assessment_of_the_same_pair_is_served_from_the_cache(self):
        calls = []
        orig = canonical._run_rules
        canonical._run_rules = lambda r, j: calls.append(1) or orig(r, j)
        try:
            a = canonical.assess(self.conn, self.resume, JOB, job_hash="h1")
            b = canonical.assess(self.conn, self.resume, JOB, job_hash="h1")
            self.assertEqual(len(calls), 1)
            self.assertEqual(a, b)
            canonical.assess(self.conn, self.resume + "\nNew line.", JOB, job_hash="h1")     # resume changed
            canonical.assess(self.conn, self.resume, JOB, job_hash="h2")                    # posting changed
            self.assertEqual(len(calls), 3)
        finally:
            canonical._run_rules = orig

    def test_display_copy_is_keyed_by_resume_and_posting_version(self):
        bridge.store_enrichment(self.conn, "u1", 7, "rv1", "h1", "completed", payload={"verdict": "stretch"})
        self.assertEqual(bridge.enrichment_for(self.conn, "u1", "rv1", {7: "h1"})[7]["status"], "completed")
        self.assertEqual(bridge.enrichment_for(self.conn, "u1", "rv2", {7: "h1"}), {})     # resume changed
        self.assertEqual(bridge.enrichment_for(self.conn, "u1", "rv1", {7: "h2"}), {})     # posting changed
        self.assertEqual(bridge.enrichment_for(self.conn, "u2", "rv1", {7: "h1"}), {})     # another person

    def test_a_finished_review_is_not_hidden_by_a_later_pending_or_ineligible_notice(self):
        bridge.store_enrichment(self.conn, "u1", 7, "rv1", "h1", "completed", payload={"verdict": "stretch"})
        bridge.store_enrichment(self.conn, "u1", 7, "rv1", "h1", "pending")
        bridge.store_enrichment(self.conn, "u1", 7, "rv1", "h1", "ineligible", reason="clear")
        got = bridge.enrichment_for(self.conn, "u1", "rv1", {7: "h1"})[7]
        self.assertEqual((got["status"], got["payload"]), ("completed", {"verdict": "stretch"}))
        self.assertFalse(bridge.store_enrichment(self.conn, "u1", 7, "rv1", "h1", "bogus"))

    def test_fit_request_builds_profile_and_fits_by_text_and_by_posting(self):
        self.conn.execute("INSERT INTO postings (id, source_ats, board_token, external_id, title, description_text, "
                          "first_seen_at, last_seen_at, content_hash) VALUES (7, 'greenhouse', 'a', 'x', 'T', ?, 'x', 'x', 'ph')",
                          (JOB,))
        out = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "jobs": [
            {"ref": "a", "job_text": JOB}, {"ref": "b", "posting_id": 7}, {"ref": "c", "posting_id": 404}]})
        self.assertEqual(out["profile"]["schema"], "flockara.candidate_profile")
        fits = {f["ref"]: f for f in out["fits"]}
        self.assertTrue(fits["a"]["ok"] and fits["b"]["ok"])
        self.assertEqual(fits["b"]["fit"]["job"]["content_hash"], "ph")
        self.assertEqual(fits["a"]["fit"]["verdict"], fits["b"]["fit"]["verdict"])
        self.assertEqual(fits["c"]["error"], "posting_not_found")
        with self.assertRaises(bridge.BadRequest):
            bridge.fit_request(self.conn, {"resume_text": "", "jobs": [{"job_text": JOB}]})
        with self.assertRaises(bridge.BadRequest):
            bridge.fit_request(self.conn, {"resume_text": "x" * 100, "jobs": [{"job_text": JOB}] * 26})

    def test_fit_request_merges_a_verification(self):
        first = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "return_evidence_index": True,
                                               "jobs": [{"job_text": JOB, "title": "Backend Engineer"}]})
        fit = first["fits"][0]["fit"]
        self.assertEqual(fit["verification"]["status"], "none")
        gap = next(r for r in fit["requirements"] if r["status"] == "not_shown" and r["category"] == "required_skill")
        work = next(it["id"] for it in first["evidence_index"]["items"] if it["kind"] == "W")
        out = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "include_profile": False, "jobs": [{
            "job_text": JOB, "title": "Backend Engineer", "verification": {
                "changes": [{"id": gap["id"], "status": "supported", "ev": [work]},
                            {"id": "999", "status": "supported", "ev": [work]}],
                "conflicts": [], "family_ok": True, "seniority_ok": True, "model": "m", "junk": 1}}]})
        merged = out["fits"][0]["fit"]
        self.assertIsNone(out["profile"])
        self.assertEqual(merged["verification"]["status"], "verified")
        self.assertEqual(next(r for r in merged["requirements"] if r["id"] == gap["id"])["status"], "supported")
        self.assertEqual([r["id"] for r in merged["verification"]["rejected"]], ["999"])   # unknown ids never apply
        self.assertEqual(merged["preliminary"]["verdict"], fit["final"]["verdict"])
        self.assertGreaterEqual(merged["final"]["score"], fit["final"]["score"])


if __name__ == "__main__":
    unittest.main()


# --- regression: heading leaks and degree levels (2026-09-21) -------------------

REAL_STYLE_JD = """We're building the platform that keeps checkout fast.

WHAT DO WE EXPECT FROM YOU?
- 5+ years of experience building backend services in Python
- Experience with PostgreSQL and Redis

YOU SHOULD HAVE
- Hands-on experience with Kafka or another event streaming platform
- A Bachelor's degree in Computer Science or a related field

Who are you?
- You communicate clearly with product and design

Nice to have:
- Experience with Terraform
"""


class HeadingLeaks(unittest.TestCase):
    def texts(self, jd):
        from job_portal.matching.requirements import extract_requirements
        return [r.text for r in extract_requirements(jd)], extract_requirements(jd)

    def test_question_all_caps_and_bare_cue_headings_are_never_requirements(self):
        texts, reqs = self.texts(REAL_STYLE_JD)
        for heading in ("WHAT DO WE EXPECT FROM YOU?", "YOU SHOULD HAVE", "Who are you?", "Nice to have:"):
            self.assertNotIn(heading, texts)
        for kept in ("5+ years of experience building backend services in Python", "Experience with PostgreSQL and Redis",
                     "Hands-on experience with Kafka or another event streaming platform",
                     "A Bachelor's degree in Computer Science or a related field", "Experience with Terraform"):
            self.assertIn(kept, texts)
        by_text = {r.text: r for r in reqs}
        self.assertEqual(by_text["Experience with PostgreSQL and Redis"].importance, "explicit_required")
        self.assertEqual(by_text["Experience with Terraform"].importance, "preferred")

    def test_bare_cue_heading_variants(self):
        for heading in ("You should have:", "You bring", "What we're looking for", "ABOUT YOU", "Must haves"):
            texts, _ = self.texts(f"{heading}\n- Experience with Go services in production\n")
            self.assertEqual(texts, ["Experience with Go services in production"], heading)

    def test_a_question_with_a_number_is_still_a_real_ask(self):
        texts, _ = self.texts("Do you have 5+ years of Python experience?\n")
        self.assertEqual(texts, ["Do you have 5+ years of Python experience?"])

    def test_acronym_bullets_under_a_heading_are_kept(self):
        texts, _ = self.texts("Requirements\n- AWS, GCP\n- SQL\n")
        self.assertIn("AWS, GCP", texts)


def _deg(job_line: str, resume: str) -> tuple[str, dict]:
    result, _rv, _jh = canonical.assess(None, "Engineer who builds APIs.\n" + resume, "Requirements\n" + job_line + "\n")
    a = result["assessments"][0]
    return a["status"], a


class DegreeLevels(unittest.TestCase):
    def test_bs_requirement_and_ms_candidate_is_supported(self):
        status, a = _deg("A Bachelor's degree in Computer Science is required.", "Education: MS in Computer Science, Stanford")
        self.assertEqual(status, "supported")
        self.assertEqual(a["resume_evidence"], ["Education: MS in Computer Science, Stanford"])

    def test_ms_requirement_and_bs_candidate_is_not_demonstrated(self):
        status, a = _deg("A Master's degree in Computer Science is required.", "Education: BS in Computer Science, UT Austin")
        self.assertEqual(status, "not_demonstrated")
        self.assertIn("master's", a["clarification_question"])

    def test_ms_requirement_and_unrelated_ms_with_a_mandatory_field(self):
        status, a = _deg("A Master's degree in Computer Science is required.", "Education: MS in Biology, UCLA")
        self.assertEqual(status, "not_demonstrated")
        self.assertIn("Computer Science", a["clarification_question"])

    def test_related_field_turns_a_mismatch_into_a_question(self):
        status, a = _deg("BS in Computer Science or a related field is required.", "Education: BS in Electrical Engineering, MIT")
        self.assertEqual(status, "transferable")
        self.assertTrue(a["clarification_question"])

    def test_either_level_accepts_the_lower_and_abbreviations_match(self):
        self.assertEqual(_deg("Bachelor's or Master's in CS required.", "Education: B.S. in Computer Science, UW")[0], "supported")
        self.assertEqual(_deg("PhD in Machine Learning is required.", "Education: MS in Machine Learning, CMU")[0], "not_demonstrated")
        self.assertEqual(_deg("High school diploma or GED required.", "Education: Bachelor of Arts in History, Yale")[0], "supported")

    def test_skills_and_certifications_are_not_degrees(self):
        status, _ = _deg("A Master's degree is required.", "Skills: MS Office, Excel\nCertification: Certified Scrum Master")
        self.assertEqual(status, "not_demonstrated")

    def test_or_equivalent_experience_still_counts_as_a_path(self):
        status, _ = _deg("Master's degree or equivalent experience required.", "Worked 2015 to 2024 building APIs.\nEducation: BS in Physics, UT")
        self.assertEqual(status, "transferable")

    def test_the_verdict_follows(self):
        result, _, _ = canonical.assess(None, "Education: BS in Computer Science, UT\nBuilt payment APIs in Python.",
                                        "Requirements\nA Master's degree in Computer Science is required.\n")
        self.assertEqual(result["verdict"], "needs_clarification")


class MoreHeadingShapes(unittest.TestCase):
    def test_caps_headings_with_commas_or_an_ellipsis(self):
        from job_portal.matching.requirements import extract_requirements
        jd = ("MINIMUM QUALIFICATIONS, SKILLS, AND EXPERIENCE\n- Experience with Java services\n\n"
              "BONUS POINTS IF...\n- Experience with Kotlin\n\nAWS, GCP, SQL\n")
        reqs = {r.text: r for r in extract_requirements(jd)}
        self.assertNotIn("MINIMUM QUALIFICATIONS, SKILLS, AND EXPERIENCE", reqs)
        self.assertNotIn("BONUS POINTS IF...", reqs)
        self.assertEqual(reqs["Experience with Kotlin"].importance, "preferred")
        self.assertIn("Experience with Java services", reqs)

    def test_a_caps_line_with_a_real_ask_is_kept(self):
        from job_portal.matching.requirements import extract_requirements
        texts = [r.text for r in extract_requirements("***THIS ROLE REQUIRES 30-50% TRAVEL***\n")]
        self.assertEqual(texts, ["***THIS ROLE REQUIRES 30-50% TRAVEL***"])


class SharedCacheIdentity(unittest.TestCase):
    """Search (resume text) and tailoring (resume JSON) must land on the same
    resume version and job hash for the same resume and posting version, and a
    changed posting must never be served the old version's result."""

    def setUp(self):
        self.conn = _db()
        self.conn.execute("INSERT INTO postings (id, source_ats, board_token, external_id, title, description_text, "
                          "first_seen_at, last_seen_at, content_hash) VALUES (7, 'greenhouse', 'a', 'x', 'T', ?, 'x', 'x', 'ph1')",
                          (JOB,))

    def test_search_and_tailoring_share_one_identity(self):
        text = profile.profile_text(PARSER_RESUME)
        search = bridge.fit_request(self.conn, {"resume_text": text, "jobs": [{"posting_id": 7, "job_hash": "ph1",
                                                                             "job_text": JOB[:40]}]})
        tailoring = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "jobs": [
            {"posting_id": 7, "job_hash": "ph1", "job_text": "the snapshot text, formatted differently " + JOB}]})
        a, b = search["fits"][0]["fit"], tailoring["fits"][0]["fit"]
        self.assertEqual((a["resume_version"], a["job"]["content_hash"]), (b["resume_version"], b["job"]["content_hash"]))
        self.assertEqual((a["job"]["content_hash"], a["job"]["posting_id"]), ("ph1", 7))

    def test_a_changed_posting_falls_back_to_the_callers_text(self):
        self.conn.execute("UPDATE postings SET content_hash = 'ph2', description_text = 'Requirements\\nMust have Rust.\\n'")
        out = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "jobs": [
            {"posting_id": 7, "job_hash": "ph1", "job_text": JOB}]})
        fit = out["fits"][0]["fit"]
        self.assertEqual(fit["job"]["content_hash"], engine_v2.job_hash_for(fit["job"]["title"], JOB))
        self.assertIsNone(fit["job"]["posting_id"])
        self.assertIn("Kafka", " ".join(r["text"] for r in fit["requirements"]))      # the caller's text, not the new posting
        missing = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "jobs": [{"posting_id": 7, "job_hash": "ph1"}]})
        self.assertEqual(missing["fits"][0]["error"], "posting_changed")

    def test_a_callers_hash_label_never_keys_other_text(self):
        out = bridge.fit_request(self.conn, {"resume_json": PARSER_RESUME, "jobs": [{"job_text": JOB, "job_hash": "ph1"}]})
        fit = out["fits"][0]["fit"]
        self.assertEqual(fit["job"]["content_hash"], engine_v2.job_hash_for(fit["job"]["title"], JOB))


class QuoteMatching(unittest.TestCase):
    def test_dash_and_quote_style_do_not_break_a_real_quote(self):
        resume = "Built the matching engine " + chr(0x2014) + " 5M transactions/day " + chr(0x2019) + "ish."
        found = canonical._locate("built the matching engine - 5M transactions/day 'ish.", canonical.normalize_ws(resume),
                                  canonical.normalize_ws(resume).lower())
        self.assertEqual(found, canonical.normalize_ws(resume))            # the resume's own characters come back

    def test_or_related_degree_is_a_relaxed_field(self):
        status, a = _deg("Bachelor's degree in computer science or related degree / experience.",
                         "Education: M.S. in Computer Engineering, University of Bridgeport")
        self.assertEqual(status, "transferable")


class ReviewHardening(unittest.TestCase):
    def test_a_raise_with_any_line_not_in_the_resume_is_rejected(self):
        resume = profile.profile_text(PARSER_RESUME)
        result, _, _ = canonical.assess(None, resume, JOB)
        rid = next(a["requirement_id"] for a in result["assessments"] if a["status"] == "not_demonstrated")
        merged, applied, rejected = canonical.apply_ai_overrides(result, [{
            "requirement_id": rid, "status": "transferable",
            "evidence": ["Ran services on Kubernetes with Terraform.", "Must have experience with Kafka."]}], resume, JOB)
        self.assertEqual(applied, [])
        self.assertEqual(rejected[0]["why"], "a quoted line is not in the resume")

    def test_a_years_minimum_caps_an_unproven_raise_at_transferable(self):
        job = "Requirements\nMust have 6+ years of experience with Kafka streaming.\n"
        resume = "Engineer.\nBuilt event pipelines on Kafka for 3 years at Payco.\nRan Kafka clusters in production."
        result, _, _ = canonical.assess(None, resume, job)
        merged, applied, _ = canonical.apply_ai_overrides(result, [{
            "requirement_id": "1", "status": "supported", "evidence": ["Ran Kafka clusters in production."]}], resume, job)
        self.assertEqual(applied[0]["to"], "transferable")
        merged, applied, _ = canonical.apply_ai_overrides(result, [{
            "requirement_id": "1", "status": "supported", "evidence": ["Built event pipelines on Kafka for 3 years at Payco."]}],
            resume, job)
        self.assertEqual(applied[0]["to"], "transferable")                  # 3 shown, 6 asked


class TimelineAndAge(unittest.TestCase):
    def test_timeline_plan_headings_are_not_requirements(self):
        from job_portal.matching.requirements import extract_requirements
        jd = ("KEY OUTCOMES BY 1 YEAR\n- Own the billing service end to end\n\nBY 1 YEAR...\n- Lead the migration to Postgres\n\n"
              "In your first 90 days:\n- Ship your first feature\n\nRequirements\n- 5+ years of experience with Python\n")
        texts = [r.text for r in extract_requirements(jd)]
        for heading in ("KEY OUTCOMES BY 1 YEAR", "BY 1 YEAR...", "In your first 90 days:"):
            self.assertNotIn(heading, texts)
        self.assertIn("5+ years of experience with Python", texts)
        self.assertIn("Own the billing service end to end", texts)

    def test_an_age_rule_is_not_a_years_of_experience_minimum(self):
        from job_portal.matching.requirements import extract_requirements
        r = extract_requirements("Requirements\n- Must be at least 18 years of age with a valid driver's license\n")[0]
        self.assertNotIn("years", r.constraints)
        r = extract_requirements("Requirements\n- 3+ years of experience in logistics\n")[0]
        self.assertEqual(r.constraints["years"], 3)


class StalePending(unittest.TestCase):
    def test_an_old_pending_review_is_treated_as_failed_so_the_page_never_sticks(self):
        conn = _db()
        bridge.store_enrichment(conn, "u1", 7, "rv1", "h1", "pending")
        self.assertEqual(bridge.enrichment_for(conn, "u1", "rv1", {7: "h1"})[7]["status"], "pending")
        conn.execute("UPDATE fit_ai_enrichment SET updated_at = '2020-01-01T00:00:00Z'")
        self.assertEqual(bridge.enrichment_for(conn, "u1", "rv1", {7: "h1"})[7]["status"], "failed")
