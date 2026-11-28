"""Shared fit intelligence, Job Portal side, through the real app: the signed
canonical fit endpoint Flockara pulls from, the fit_enrichment back channel
action, and the fit check on search results and in the drawer. The only thing
faked is the outbound call to Flockara (flockara_web._post_json), and the
background thread is run inline so the test can see what it wrote.

    ./venv/bin/python -m unittest discover -s job_portal/tests -t .
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time

# test_flockara must be imported FIRST: it points JOBPORTAL_DB and friends at a
# temporary directory at import time, and web.py reads its config when it is
# imported. Importing web first once made a run write to the live database.
from job_portal.tests.test_flockara import _TMP, Base, secret  # noqa: E402  (must stay first)
from job_portal import flockara_web, web  # noqa: E402
from job_portal.matching import bridge  # noqa: E402

JOB_TEXT = ("Requirements\nExperience with Python and Django is required.\nMust have experience with Kafka.\n\n"
            "Preferred qualifications\nExperience with Snowflake is a plus.\n" + "We build payments software. " * 5)
RESUME = ("Backend engineer, 9 years.\nBuilt payment APIs in Python and Django on PostgreSQL.\n"
          "Ran services on Kubernetes with Terraform.\nSkills: Airflow, dbt")
RESUME_JSON = {"summary": "Backend engineer.", "skills": {"languages": ["Python"]},
               "experience": [{"company": "Payco", "title": "Senior Engineer", "start_date": "2020-01", "end_date": "2024-01",
                               "bullets": ["Built payment APIs in Python and Django on PostgreSQL."]}]}


def signed(purpose: str, body: bytes) -> dict:
    ts = str(int(time.time()))
    sig = hmac.new(secret(purpose).encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"content-type": "application/json", "x-flockara-timestamp": ts, "x-flockara-signature": sig}


class FitBase(Base):
    flags = "unified_identity=on,fit_intelligence=on"

    def setUp(self):
        # Refuse to touch anything but the temporary test database.
        assert str(web.cfg.db_path).startswith(_TMP), f"tests must never use {web.cfg.db_path}"
        super().setUp()
        self.legacy("real", "real-pass-123")
        self.c = self.fresh()
        self.c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        conn = self.conn()
        for pid, title in ((7, "Backend Engineer"), (8, "Payments Engineer")):
            conn.execute("INSERT INTO postings (id, source_ats, board_token, external_id, title, company_name, locations, "
                         "description_text, apply_url, first_seen_at, last_seen_at, content_hash, status) VALUES "
                         "(?, 'greenhouse', 'acme', ?, ?, 'Acme', '[]', ?, 'https://x.example/j', 'x', 'x', ?, 'open')",
                         (pid, f"g-{pid}", title, JOB_TEXT, f"hash-{pid}"))
        conn.commit(); conn.close()
        self.sent = []
        self.answer = lambda body: (200, {"results": []})
        self._orig_post = flockara_web._post_json
        flockara_web._post_json = lambda url, headers, body: (self.sent.append((url, headers, body)) or self.answer(json.loads(body)))
        self._orig_start = flockara_web.start_ai_review
        flockara_web.start_ai_review = lambda *a: flockara_web.send_ai_review(*a)    # inline, not a thread
        self._orig_bg = web.start_fit_background
        web.start_fit_background = lambda *a: web._fit_background(*a)             # inline, not a thread

    def tearDown(self):
        flockara_web._post_json = self._orig_post
        flockara_web.start_ai_review = self._orig_start
        web.start_fit_background = self._orig_bg
        super().tearDown()


class CanonicalFitEndpoint(FitBase):
    def call(self, data, purpose="fit"):
        body = json.dumps(data).encode()
        return self.fresh().post("/flockara/fit", content=body, headers=signed(purpose, body))

    def test_signed_call_returns_profile_and_canonical_fits(self):
        r = self.call({"resume_json": RESUME_JSON, "jobs": [{"ref": "a", "job_text": JOB_TEXT}, {"ref": "b", "posting_id": 7}]})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["profile"]["schema"], "flockara.candidate_profile")
        self.assertEqual([f["ref"] for f in d["fits"]], ["a", "b"])
        self.assertEqual((d["fits"][1]["fit"]["job"]["content_hash"], d["fits"][1]["fit"]["job"]["posting_id"]), ("hash-7", 7))
        self.assertIn(d["fits"][0]["fit"]["verdict"], ("good_fit", "needs_review", "stretch", "not_fit"))
        self.assertEqual(d["fits"][0]["fit"]["verification"]["status"], "none")          # preliminary until verified

    def test_unsigned_wrongly_signed_or_stale_calls_are_refused(self):
        body = json.dumps({"resume_text": RESUME, "jobs": [{"job_text": JOB_TEXT}]}).encode()
        self.assertEqual(self.fresh().post("/flockara/fit", content=body).status_code, 401)
        self.assertEqual(self.call({"resume_text": RESUME, "jobs": [{"job_text": JOB_TEXT}]}, purpose="workspace").status_code, 401)
        h = signed("fit", body); h["x-flockara-timestamp"] = str(int(time.time()) - 600)
        self.assertEqual(self.fresh().post("/flockara/fit", content=body, headers=h).status_code, 401)

    def test_bad_request_is_a_400_not_a_crash(self):
        self.assertEqual(self.call({"resume_text": RESUME, "jobs": []}).status_code, 400)
        self.assertEqual(self.call({"jobs": [{"job_text": JOB_TEXT}]}).status_code, 400)


class BackChannel(FitBase):
    def push(self, info):
        body = json.dumps({"action": "fit_enrichment", "user": info}).encode()
        return self.fresh().post("/flockara/backchannel", content=body, headers=signed("backchannel", body))

    def test_review_result_is_stored_for_that_person_and_versions(self):
        info = {"user": "real", "posting": 7, "resume_version": "rv1", "job_hash": "hash-7", "status": "completed",
                "fit": {"verdict": "stretch", "ai": {"summary": "Close"}}}
        self.assertEqual(self.push(info).status_code, 200)
        conn = self.conn()
        try:
            got = bridge.enrichment_for(conn, "real", "rv1", {7: "hash-7"})[7]
        finally:
            conn.close()
        self.assertEqual((got["status"], got["payload"]["verdict"]), ("completed", "stretch"))

    def test_unknown_person_or_bad_status_is_refused(self):
        self.assertEqual(self.push({"user": "ghost", "posting": 7, "resume_version": "rv", "job_hash": "h",
                                    "status": "completed"}).status_code, 400)
        self.assertEqual(self.push({"user": "real", "posting": 7, "resume_version": "rv", "job_hash": "h",
                                    "status": "exploded"}).status_code, 400)


class SearchAndDrawer(FitBase):
    def search(self, **extra):
        return self.c.post("/search", data={"resume_text": RESUME, "limit": "50", **extra})

    def test_search_answers_at_once_and_the_check_arrives_by_poll(self):
        calls = []
        web.start_fit_background = lambda *a: calls.append(a)                  # nothing runs on the request
        r = self.search()
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("fitv--", r.text)                                      # nothing computed inline
        self.assertIn('data-ai-poll="7,8"', r.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.c.post("/fit/ai-status", data={"resume_text": RESUME, "ids": ["7", "8"]}).json()["pending"], 2)
        web._fit_background(*calls[0])
        s = self.c.post("/fit/ai-status", data={"resume_text": RESUME, "ids": ["7", "8"]}).json()
        self.assertIn("fitv--prelim", s["items"]["7"]["html"])
        self.assertIn("Preliminary fit:", s["items"]["7"]["html"])

    def test_results_show_the_canonical_fit_and_offer_the_top_pairs_to_flockara(self):
        r = self.search()
        self.assertEqual(r.status_code, 200)
        self.assertIn("fitv--prelim", self.search().text)                        # known now, shown inline, labelled preliminary
        self.assertIn('data-ai-poll="', r.text)
        self.assertEqual(len(self.sent), 2)            # this stub records nothing, so the second search offers again
        url, headers, body = self.sent[0]
        self.assertTrue(url.endswith("/api/workspace/fit/enrich"))
        expected = hmac.new(secret("workspace").encode(), headers["x-flockara-timestamp"].encode() + b"." + body,
                            hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-flockara-signature"], expected)
        payload = json.loads(body)
        self.assertEqual((payload["legacy_user_id"], payload["trigger"]), ("real", "search"))
        self.assertEqual(payload["resume_version"], web._rv(RESUME, {}))
        self.assertEqual(sorted(c["posting_id"] for c in payload["candidates"]), [7, 8])
        c = payload["candidates"][0]
        self.assertNotIn("job_text", c)                                   # Tailorbird fetches what it verifies itself
        self.assertNotIn("fit", c)
        self.assertTrue(c["title"] and c["job_hash"].startswith("hash-") and c["rank"] in (1, 2))
        self.assertIn(c["preliminary"]["verdict"], ("good_fit", "needs_review", "stretch", "not_fit"))
        self.assertIsInstance(c["relative_score"], int)                   # the search's own standing, for eligibility

    def test_answers_are_recorded_and_a_repeat_search_does_not_ask_again(self):
        rv = web._rv(RESUME, {})
        self.answer = lambda body: (200, {"results": [
            {"posting_id": 7, "status": "completed", "fit": {"verdict": "stretch", "verification": {"status": "verified"},
                                                             "final": {"verdict": "stretch", "reason": "Close"}}},
            {"posting_id": 8, "status": "ineligible", "reason": "clear_result"}]})
        self.search()
        r = self.search()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual([c["posting_id"] for c in json.loads(self.sent[1][2])["candidates"]], [8])   # never the verified one
        self.assertIn("Verified fit: Stretch", r.text)
        s = self.c.post("/fit/ai-status", data={"resume_text": RESUME, "ids": ["7", "8"]}).json()
        self.assertEqual((s["items"]["7"]["status"], s["items"]["8"]["status"], s["pending"]), ("completed", "ineligible", 0))
        conn = self.conn()
        try:
            self.assertEqual(bridge.enrichment_for(conn, "real", rv, {7: "hash-7"})[7]["status"], "completed")
        finally:
            conn.close()

    def test_the_poll_reports_pending_while_the_background_offer_runs(self):
        web.start_fit_background = lambda *a: None                            # the offer has not run yet
        self.search()
        idle = self.c.post("/fit/ai-status", data={"resume_text": RESUME, "ids": ["7", "8"]}).json()["pending"]
        web._IN_FLIGHT[("real", web._rv(RESUME, {}))] = 1
        try:
            busy = self.c.post("/fit/ai-status", data={"resume_text": RESUME, "ids": ["7", "8"]}).json()["pending"]
        finally:
            web._IN_FLIGHT.clear()
        self.assertEqual(busy, idle + 1)

    def test_a_paused_answer_is_offered_again_once_the_cause_clears(self):
        self.answer = lambda body: (200, {"results": [{"posting_id": p, "status": "off", "reason": "daily_cap_reached"}
                                                      for p in (7, 8)], "state": "daily_cap_reached"})
        self.search()
        self.answer = lambda body: (200, {"results": [{"posting_id": 7, "status": "pending"}, {"posting_id": 8, "status": "pending"}],
                                          "state": "ready"})
        self.search()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(sorted(c["posting_id"] for c in json.loads(self.sent[1][2])["candidates"]), [7, 8])

    def test_a_changed_posting_asks_again(self):
        self.answer = lambda body: (200, {"results": [{"posting_id": 7, "status": "completed", "fit": {"verdict": "stretch"}},
                                                      {"posting_id": 8, "status": "completed", "fit": {"verdict": "stretch"}}]})
        self.search()
        conn = self.conn(); conn.execute("UPDATE postings SET content_hash = 'hash-7b' WHERE id = 7"); conn.commit(); conn.close()
        self.search()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual([c["posting_id"] for c in json.loads(self.sent[1][2])["candidates"]], [7])

    def test_flockara_down_never_breaks_search(self):
        flockara_web._post_json = lambda *a: (_ for _ in ()).throw(RuntimeError("refused"))
        r = self.search()
        self.assertEqual(r.status_code, 200)
        self.assertIn("Backend Engineer", r.text)

    def test_flag_off_or_no_resume_means_no_fit_and_no_call(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        r = self.search()
        self.assertNotIn("fitv--", r.text)
        self.assertNotIn("fit-panel", self.c.get("/job/7").text)
        os.environ["FLOCKARA_FLAGS"] = self.flags
        self.c.post("/search", data={"limit": "50"})
        self.assertEqual(self.sent, [])

    def test_drawer_panel_shows_the_fit_and_offers_a_detail_review(self):
        self.assertIn('id="fit-panel"', self.c.get("/job/7").text)
        r = self.c.post("/job/7/fit", data={"resume_text": RESUME})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Fit for your resume", r.text)
        self.assertIn("Must have experience with Kafka.", r.text)
        self.assertIn("data-fit-poll", r.text)
        self.assertEqual(json.loads(self.sent[0][2])["trigger"], "detail")
        # a poll never asks again
        self.c.post("/job/7/fit", data={"resume_text": RESUME, "poll": "1"})
        self.assertEqual(len(self.sent), 1)

    def test_drawer_shows_the_review_once_it_is_in(self):
        rv = web._rv(RESUME, {})
        conn = self.conn()
        bridge.store_enrichment(conn, "real", 7, rv, "hash-7", "completed", payload={
            "verdict": "stretch", "preferred_gaps": [], "verification": {"status": "verified"},
            "final": {"verdict": "stretch", "reason": "A close match on payments.", "confidence": "high",
                      "strengths": [{"text": "Payments APIs", "evidence": ["Built payment APIs."]}],
                      "gaps": [{"text": "No Kafka shown"}],
                      "conflicts": [{"text": "Needs <b>sponsorship</b>", "verified": True}]}})
        conn.close()
        r = self.c.post("/job/7/fit", data={"resume_text": RESUME})
        for t in ("Verified", "A close match on payments.", "Payments APIs", "No Kafka shown", "Hard conflicts",
                  "Needs &lt;b&gt;sponsorship&lt;/b&gt;"):
            self.assertIn(t, r.text)
        self.assertNotIn("data-fit-poll", r.text)
        self.assertEqual(self.sent, [])


class TailorbirdResume(FitBase):
    def setUp(self):
        super().setUp()
        self.answer = lambda body: (200, {"resumes": [{"slug": "soma-master", "label": "Soma", "resume_json": RESUME_JSON}]})

    def test_list_and_use_a_tailorbird_resume(self):
        r = self.c.post("/resume/flockara")
        self.assertIn('data-fk-resume="soma-master"', r.text)
        url, headers, body = self.sent[-1]
        self.assertTrue(url.endswith("/api/workspace/fit/resumes"))
        self.assertEqual(json.loads(body), {"legacy_user_id": "real"})
        r = self.c.post("/resume", data={"flockara_resume": "soma-master"})
        from job_portal.matching.profile import profile_text
        self.assertIn("Resume loaded", r.text)
        self.assertIn("Built payment APIs in Python and Django on PostgreSQL.", r.text)
        text = profile_text(RESUME_JSON)
        self.assertIn(text.splitlines()[0], r.text)
        self.assertIn("Use a resume from Tailorbird", self.c.post("/resume", data={}).text)

    def test_unknown_resume_or_flag_off(self):
        r = self.c.post("/resume", data={"flockara_resume": "someone-else"})
        self.assertIn("could not be loaded", r.text)
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(self.c.post("/resume/flockara").text, "")
        self.assertNotIn("Use a resume from Tailorbird", self.c.post("/resume", data={}).text)

    def test_hand_off_carries_the_posting_version(self):
        from job_portal import flockara as fk
        conn = self.conn()
        row = conn.execute("SELECT * FROM postings WHERE id = 7").fetchone(); conn.close()
        self.assertEqual(fk.job_payload(row)["source_content_hash"], "hash-7")

