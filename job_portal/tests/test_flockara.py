"""Flockara sign in and account linking, Job Portal side. Stdlib unittest, a real
temporary SQLite database and the real FastAPI app through TestClient. The only
thing faked is the one outbound call to flockara.com (flockara_web._token_post).

    ./venv/bin/python -m unittest discover -s job_portal/tests -t .
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

_TMP = tempfile.mkdtemp()
SHARED = "j" * 48
os.environ.update({
    "JOBPORTAL_DB": str(Path(_TMP) / "t.db"), "JOBPORTAL_SESSION_SECRET_FILE": str(Path(_TMP) / "s"),
    "JOBPORTAL_LOG_FILE": str(Path(_TMP) / "log"), "FLOCKARA_SHARED_SECRET": SHARED,
    "FLOCKARA_ORIGIN": "https://flockara.com", "FLOCKARA_JOBPORTAL_ORIGIN": "https://jobs.flockara.com",
    "JOBPORTAL_COOKIE_SECURE": "0", "FLOCKARA_SSO_ALLOW_ADMIN": "0", "FLOCKARA_INTERNAL_URL": "",
})

from fastapi.testclient import TestClient  # noqa: E402

from job_portal import accounts, auth, db, downloads as downloads_mod, flockara as fk, flockara_web, web  # noqa: E402

CB = "https://jobs.flockara.com/auth/flockara/callback"
LINK_CB = "https://flockara.com/link/jobportal/callback"


def secret(purpose):
    return fk.derive_secret(SHARED, purpose)


class Base(unittest.TestCase):
    flags = "unified_identity=on"

    def setUp(self):
        for f in Path(_TMP).glob("t.db*"):
            f.unlink()
        db.init_db(web.cfg.db_path)
        os.environ["FLOCKARA_FLAGS"] = self.flags
        os.environ.pop("FLOCKARA_PREVIEW_KEY", None)
        fk.rate_reset()
        self.client = TestClient(web.app, base_url="https://jobs.flockara.com", follow_redirects=False)
        self.exchange_answer = None
        self.exchange_calls = []
        self._orig = flockara_web._token_post
        flockara_web._token_post = self._fake_exchange

    def tearDown(self):
        flockara_web._token_post = self._orig

    def _fake_exchange(self, url, data):
        self.exchange_calls.append((url, data))
        a = self.exchange_answer
        return a(data) if callable(a) else a

    def conn(self):
        return db.connect(web.cfg.db_path)

    def legacy(self, username="legacy", password="legacy-pass-1", email="l@example.com", admin=False):
        c = self.conn()
        try:
            accounts.create(c, username, password, email=email, is_admin=admin)
        finally:
            c.close()
        return username

    def fresh(self):
        return TestClient(web.app, base_url="https://jobs.flockara.com", follow_redirects=False)

    def start(self, client=None, next_=""):
        c = client or self.client
        r = c.get("/auth/flockara/start" + (f"?next={next_}" if next_ else ""))
        q = parse_qs(urlparse(r.headers["location"]).query)
        return r, q

    def claims(self, q, slug="fk-abc", method="provisioned", **over):
        base = {"sub": "fid_1", "nonce": q["nonce"][0], "product": "jobportal", "email": "a@example.com",
                "name": "Ann", "legacy_user_id": slug, "link_method": method, "email_verified": True}
        base.update(over)
        return base

    def cookie_payload(self, r):
        token = re.search(r"job_portal_session=([^;]+)", r.headers["set-cookie"]).group(1)
        return web.sessions._serializer.loads(token, salt="js-session")


class LegacyUnchanged(Base):
    def test_legacy_login_works_with_flag_off_and_on(self):
        self.legacy()
        for mode in ("", "unified_identity=on"):
            os.environ["FLOCKARA_FLAGS"] = mode
            r = self.fresh().post("/login", data={"identifier": "legacy", "password": "legacy-pass-1"})
            self.assertEqual(r.status_code, 303)
            self.assertIn("job_portal_session=", r.headers["set-cookie"])
            self.assertNotIn("via", self.cookie_payload(r))

    def test_landing_shows_flockara_button_only_when_enabled(self):
        os.environ["FLOCKARA_FLAGS"] = ""
        self.assertNotIn("Continue with Flockara", self.client.get("/").text)
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        page = self.client.get("/").text
        self.assertIn("Continue with Flockara", page)
        self.assertIn("existing Job Portal login", page)

    def test_landing_sends_new_people_to_the_shared_sign_up_and_shows_the_workspace_link(self):
        page = self.client.get("/").text
        self.assertIn("https://flockara.com/signup?product=jobportal", page)
        self.assertIn("Create a Flockara account", page)
        self.legacy("real", "real-pass-123")
        c = self.fresh(); c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        self.assertIn("https://flockara.com/workspace", c.get("/jobs").text)
        os.environ["FLOCKARA_FLAGS"] = ""
        page = self.client.get("/").text
        self.assertIn("/create-account", page); self.assertNotIn("flockara.com/signup", page)

    def test_everything_404s_with_flag_off(self):
        os.environ["FLOCKARA_FLAGS"] = ""
        for path in ("/auth/flockara/start", "/auth/flockara/callback?code=a&state=b",
                     "/flockara/link/authorize?client_id=flockara"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(self.client.post("/flockara/link/token", data={}).status_code, 404)
        self.assertEqual(self.client.post("/flockara/backchannel", content=b"{}").status_code, 401)

    def test_preview_cookie_gates_internal_mode(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=internal"
        os.environ["FLOCKARA_PREVIEW_KEY"] = "preview-key-value"
        self.assertNotIn("Continue with Flockara", self.client.get("/").text)
        self.client.get("/flockara/preview?key=preview-key-value")
        self.assertIn("Continue with Flockara", self.client.get("/").text)


class SsoStart(Base):
    def test_authorize_url_is_exact_pkce_and_state_cookie_is_scoped(self):
        r, q = self.start()
        self.assertTrue(r.headers["location"].startswith("https://flockara.com/oauth/authorize?"))
        self.assertEqual(q["client_id"], ["jobportal"])
        self.assertEqual(q["redirect_uri"], [CB])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["response_type"], ["code"])
        cookie = r.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("path=/auth/flockara", cookie)
        self.assertNotIn("code_verifier", r.headers["location"])
        self.assertEqual(len(q["state"][0]) >= 24, True)

    def test_each_start_has_fresh_state_nonce_and_verifier(self):
        _r1, q1 = self.start()
        _r2, q2 = self.start(self.fresh())
        self.assertNotEqual(q1["state"], q2["state"])
        self.assertNotEqual(q1["nonce"], q2["nonce"])
        self.assertNotEqual(q1["code_challenge"], q2["code_challenge"])


class SsoCallback(Base):
    def callback(self, client, q, code="abc", state=None):
        return client.get("/auth/flockara/callback?" + urlencode({"code": code, "state": state or q["state"][0]}))

    def test_provisioned_account_is_created_and_a_product_scoped_session_issued(self):
        r, q = self.start()
        self.exchange_answer = self.claims(q)
        cb = self.callback(self.client, q)
        self.assertEqual(cb.status_code, 303, cb.text[:300])
        self.assertEqual(cb.headers["location"], "/jobs")
        p = self.cookie_payload(cb)
        self.assertEqual((p["slug"], p["via"]), ("fk-abc", "flockara"))
        self.assertLessEqual(p["exp"] - time.time(), auth.SSO_MAX_AGE)
        c = self.conn()
        row = c.execute("SELECT flockara_managed, is_admin, email FROM users WHERE slug='fk-abc'").fetchone()
        c.close()
        self.assertEqual((row["flockara_managed"], row["is_admin"]), (1, 0))
        self.assertEqual(self.client.get("/jobs").status_code, 200)
        self.assertEqual(self.exchange_calls[0][1]["client_secret"], secret("client:jobportal"))
        self.assertEqual(self.exchange_calls[0][1]["redirect_uri"], CB)
        self.assertEqual(len(self.exchange_calls[0][1]["code_verifier"]), 64)

    def test_second_sign_in_reuses_the_same_account(self):
        for _ in range(2):
            c = self.fresh()
            _r, q = self.start(c)
            self.exchange_answer = self.claims(q)
            self.assertEqual(self.callback(c, q).status_code, 303)
        c = self.conn()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        c.close()

    def test_next_is_preserved_only_when_local(self):
        c = self.fresh()
        _r, q = self.start(c, next_="/fit")
        self.exchange_answer = self.claims(q)
        self.assertEqual(self.callback(c, q).headers["location"], "/fit")
        c = self.fresh()
        _r, q = self.start(c, next_="//evil.example")
        self.exchange_answer = self.claims(q)
        self.assertEqual(self.callback(c, q).headers["location"], "/jobs")

    def test_state_mismatch_never_calls_flockara(self):
        _r, q = self.start()
        cb = self.callback(self.client, q, state="forged-state")
        self.assertEqual(cb.status_code, 400)
        self.assertEqual(self.exchange_calls, [])
        self.assertNotIn("job_portal_session", cb.headers.get("set-cookie", ""))

    def test_callback_without_the_starting_browsers_cookie_is_refused(self):
        _r, q = self.start()
        other = self.fresh()             # the victim's browser: no state cookie
        cb = self.callback(other, q)
        self.assertEqual(cb.status_code, 400)
        self.assertEqual(self.exchange_calls, [])

    def test_tampered_state_cookie_is_refused(self):
        _r, q = self.start()
        self.client.cookies.set("fk_sso", "garbage.value.here", path="/auth/flockara")
        self.assertEqual(self.callback(self.client, q).status_code, 400)

    def test_nonce_mismatch_and_wrong_product_are_refused(self):
        _r, q = self.start()
        self.exchange_answer = self.claims(q, nonce="someone-elses")
        self.assertEqual(self.callback(self.client, q).status_code, 400)
        c = self.fresh(); _r, q = self.start(c)
        self.exchange_answer = self.claims(q, product="tailorbird")
        self.assertEqual(self.callback(c, q).status_code, 400)

    def test_flockara_failure_is_reported_humanely(self):
        _r, q = self.start()
        self.exchange_answer = None
        cb = self.callback(self.client, q)
        self.assertEqual(cb.status_code, 400)
        self.assertNotIn("Traceback", cb.text)
        flockara_web._token_post = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
        c = self.fresh(); _r, q = self.start(c)
        cb = self.callback(c, q)
        self.assertEqual(cb.status_code, 400)
        self.assertNotIn("boom", cb.text)

    def test_error_from_flockara_is_handled(self):
        _r, q = self.start()
        cb = self.client.get("/auth/flockara/callback?" + urlencode({"error": "access_denied", "state": q["state"][0]}))
        self.assertEqual(cb.status_code, 400)

    def test_linked_legacy_account_signs_in_as_that_account(self):
        self.legacy("real", "real-pass-123")
        _r, q = self.start()
        self.exchange_answer = self.claims(q, slug="real", method="password_both")
        cb = self.callback(self.client, q)
        self.assertEqual(cb.status_code, 303)
        self.assertEqual(self.cookie_payload(cb)["slug"], "real")

    def test_link_to_missing_legacy_account_explains_and_does_not_create_one(self):
        _r, q = self.start()
        self.exchange_answer = self.claims(q, slug="ghost", method="password_both")
        cb = self.callback(self.client, q)
        self.assertEqual(cb.status_code, 400)
        self.assertIn("no longer exists", cb.text)
        c = self.conn(); self.assertEqual(c.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0); c.close()

    def test_provisioned_claim_cannot_take_over_a_real_legacy_account(self):
        self.legacy("real", "real-pass-123")
        _r, q = self.start()
        self.exchange_answer = self.claims(q, slug="real", method="provisioned")
        self.assertEqual(self.callback(self.client, q).status_code, 400)

    def test_linked_claim_cannot_open_a_managed_account(self):
        c = self.conn(); accounts.create_managed(c, "fk-x", email="x@example.com", label="X"); c.close()
        _r, q = self.start()
        self.exchange_answer = self.claims(q, slug="fk-x", method="password_both")
        self.assertEqual(self.callback(self.client, q).status_code, 400)

    def test_admin_account_cannot_be_entered_through_sso_by_default(self):
        self.legacy("boss", "boss-pass-123", admin=True)
        _r, q = self.start()
        self.exchange_answer = self.claims(q, slug="boss", method="password_both")
        cb = self.callback(self.client, q)
        self.assertEqual(cb.status_code, 403)
        self.assertNotIn("job_portal_session", cb.headers.get("set-cookie", ""))

    def test_state_cookie_is_single_use(self):
        _r, q = self.start()
        self.exchange_answer = self.claims(q)
        self.assertEqual(self.callback(self.client, q).status_code, 303)
        again = self.callback(self.client, q)
        self.assertEqual(again.status_code, 400)       # the cookie was cleared by the first callback


class SessionRules(Base):
    def sso_session(self):
        c = self.fresh(); _r, q = self.start(c)
        self.exchange_answer = self.claims(q)
        cb = c.get("/auth/flockara/callback?" + urlencode({"code": "abc", "state": q["state"][0]}))
        return c, cb

    def test_sso_session_expires_after_an_hour(self):
        c, _cb = self.sso_session()
        self.assertEqual(c.get("/jobs").status_code, 200)
        real = time.time
        time.time = lambda: real() + auth.SSO_MAX_AGE + 5
        try:
            self.assertEqual(c.get("/jobs").status_code, 303)
        finally:
            time.time = real

    def test_epoch_bump_ends_only_flockara_sessions_and_not_the_legacy_one(self):
        self.legacy("real", "real-pass-123")
        c, _cb = self.sso_session()
        # a legacy session for a different account is unaffected by revoking the SSO user
        legacy = self.fresh()
        legacy.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        conn = self.conn(); accounts.bump_sso_epoch(conn, "fk-abc"); accounts.bump_sso_epoch(conn, "real"); conn.close()
        self.assertEqual(c.get("/jobs").status_code, 303)
        self.assertEqual(legacy.get("/jobs").status_code, 200)

    def test_managed_account_cannot_sign_in_with_a_legacy_password_or_email(self):
        self.sso_session()
        c = self.conn()
        self.assertIsNone(accounts.verify(c, "fk-abc", "anything"))
        self.assertIsNone(accounts.verify(c, "a@example.com", "anything"))
        c.close()
        r = self.fresh().post("/login", data={"identifier": "a@example.com", "password": "anything"})
        self.assertEqual(r.status_code, 401)

    def test_managed_account_does_not_shadow_a_legacy_account_with_the_same_email(self):
        c = self.conn(); accounts.create_managed(c, "fk-abc", email="dup@example.com", label="Managed"); c.close()
        self.legacy("real", "real-pass-123", email="dup@example.com")
        r = self.fresh().post("/login", data={"identifier": "dup@example.com", "password": "real-pass-123"})
        self.assertEqual(r.status_code, 303)

    def test_forged_via_cookie_for_a_managed_account_needs_the_signing_secret(self):
        c = self.conn(); accounts.create_managed(c, "fk-abc", email="a@example.com", label="A"); c.close()
        forged = self.fresh()
        forged.cookies.set("job_portal_session", "eyJzbHVnIjoiZmstYWJjIn0.x.y")
        self.assertEqual(forged.get("/jobs").status_code, 303)

    def test_legacy_password_change_ends_sso_sessions_of_the_same_account(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh(); _r, q = self.start(c)
        self.exchange_answer = self.claims(q, slug="real", method="password_both")
        c.get("/auth/flockara/callback?" + urlencode({"code": "abc", "state": q["state"][0]}))
        self.assertEqual(c.get("/jobs").status_code, 200)
        conn = self.conn(); accounts.set_password(conn, "real", "new-pass-12345"); conn.close()
        self.assertEqual(c.get("/jobs").status_code, 303)      # auth_version bump kills it


class BannerRules(Base):
    def test_banner_for_legacy_login_but_not_for_flockara_login_and_dismissable(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh()
        c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        self.assertIn("Create or connect a Flockara account", c.get("/jobs").text)
        self.assertIn("https://flockara.com/connect?source=jobportal", c.get("/jobs").text)
        c.get("/flockara/banner/dismiss")
        self.assertNotIn("Create or connect a Flockara account", c.get("/jobs").text)
        s = self.fresh(); _r, q = self.start(s)
        self.exchange_answer = self.claims(q)
        s.get("/auth/flockara/callback?" + urlencode({"code": "abc", "state": q["state"][0]}))
        self.assertNotIn("Create or connect a Flockara account", s.get("/jobs").text)

    def test_no_banner_when_flag_off(self):
        os.environ["FLOCKARA_FLAGS"] = ""
        self.legacy("real", "real-pass-123")
        c = self.fresh(); c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        self.assertNotIn("Flockara account", c.get("/jobs").text)


class LinkProvider(Base):
    def challenge(self, verifier="v" * 64):
        return fk.pkce_challenge(verifier)

    def params(self, **over):
        p = {"response_type": "code", "client_id": "flockara", "redirect_uri": LINK_CB, "state": "state-123456",
             "code_challenge": self.challenge(), "code_challenge_method": "S256"}
        p.update(over)
        return p

    def form(self, client, **over):
        r = client.get("/flockara/link/authorize?" + urlencode(self.params()))
        self.assertEqual(r.status_code, 200, r.text[:200])
        field = re.search(r'name="csrf" value="([0-9a-f]+)"', r.text).group(1)
        data = {"csrf": field, "state": "state-123456", "challenge": self.challenge(), "redirect_uri": LINK_CB,
                "client_id": "flockara", "method": "S256", "identifier": "real", "password": "real-pass-123"}
        data.update(over)
        return data

    def token(self, code, **over):
        d = {"grant_type": "authorization_code", "code": code, "client_id": "flockara",
             "client_secret": secret("client:flockara-link"), "redirect_uri": LINK_CB, "code_verifier": "v" * 64}
        d.update(over)
        return self.client.post("/flockara/link/token", data=d)

    def issue_code(self):
        self.legacy("real", "real-pass-123", email="real@example.com")
        c = self.fresh()
        r = c.post("/flockara/link/authorize", data=self.form(c))
        self.assertEqual(r.status_code, 303, r.text[:300])
        return parse_qs(urlparse(r.headers["location"]).query)

    def test_only_the_registered_redirect_and_client_are_accepted(self):
        for over in ({"redirect_uri": "https://evil.example/cb"}, {"client_id": "other"}, {"code_challenge_method": "plain"},
                     {"code_challenge": "short"}, {"state": ""}, {"response_type": "token"}):
            r = self.client.get("/flockara/link/authorize?" + urlencode(self.params(**over)))
            self.assertEqual(r.status_code, 400, over)
            self.assertNotIn("location", r.headers)

    def test_password_is_required_every_time_even_with_a_signed_in_session(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh(); c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        page = c.get("/flockara/link/authorize?" + urlencode(self.params()))
        self.assertIn('name="password"', page.text)
        data = self.form(c, password="")
        self.assertEqual(c.post("/flockara/link/authorize", data=data).status_code, 200)   # form re-shown, no code

    def test_wrong_password_never_issues_a_code(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh()
        r = c.post("/flockara/link/authorize", data=self.form(c, password="nope-nope-1"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("not right", r.text)
        self.assertNotIn("location", r.headers)

    def test_post_without_csrf_is_refused(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh()
        data = self.form(c)
        data["csrf"] = "0" * 64
        self.assertEqual(c.post("/flockara/link/authorize", data=data).status_code, 403)
        other = self.fresh()                 # a token minted for another browser
        data = self.form(c)
        self.assertEqual(other.post("/flockara/link/authorize", data=data).status_code, 403)

    def test_cross_origin_post_is_refused(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh(); data = self.form(c)
        self.assertEqual(c.post("/flockara/link/authorize", data=data, headers={"origin": "https://evil.example"}).status_code, 403)

    def test_guessing_passwords_is_rate_limited(self):
        self.legacy("real", "real-pass-123")
        c = self.fresh()
        for _ in range(5):
            c.post("/flockara/link/authorize", data=self.form(c, password="bad-bad-bad"))
        r = c.post("/flockara/link/authorize", data=self.form(c))     # even the right password
        self.assertEqual(r.status_code, 429)

    def test_cancel_returns_access_denied_with_state(self):
        c = self.fresh()
        r = c.post("/flockara/link/authorize", data=self.form(c, cancel="1"))
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=access_denied", r.headers["location"])
        self.assertIn("state=state-123456", r.headers["location"])

    def test_full_exchange_returns_the_account_and_is_pkce_bound(self):
        q = self.issue_code()
        self.assertEqual(q["state"], ["state-123456"])
        r = self.token(q["code"][0])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"legacy_user_id": "real", "email": "real@example.com", "name": "real"})
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_code_single_use_expiry_verifier_redirect_and_client_secret(self):
        q = self.issue_code()
        code = q["code"][0]
        self.assertEqual(self.token(code, code_verifier="w" * 64).status_code, 400)
        self.assertEqual(self.token(code).status_code, 400)                    # burned by the failed attempt
        code = self.issue_code_again()
        self.assertEqual(self.token(code, redirect_uri="https://evil.example/cb").status_code, 400)
        code = self.issue_code_again()
        self.assertEqual(self.token(code, client_secret="nope").status_code, 401)
        code = self.issue_code_again()
        c = self.conn(); c.execute("UPDATE flockara_link_code SET expires_at = '2020-01-01T00:00:00Z'"); c.commit(); c.close()
        self.assertEqual(self.token(code).status_code, 400)
        self.assertEqual(self.token("x", grant_type="password").status_code, 400)

    def issue_code_again(self):
        c = self.fresh()
        r = c.post("/flockara/link/authorize", data=self.form(c))
        return parse_qs(urlparse(r.headers["location"]).query)["code"][0]

    def test_a_managed_account_cannot_be_linked_by_password(self):
        c = self.conn(); accounts.create_managed(c, "fk-abc", email="a@example.com", label="A"); c.close()
        cl = self.fresh()
        r = cl.post("/flockara/link/authorize", data=self.form(cl, identifier="fk-abc", password="x"))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("location", r.headers)


class Backchannel(Base):
    def call(self, body: dict, secret_=None, ts=None, sig=None):
        raw = json.dumps(body).encode()
        ts = ts or str(int(time.time()))
        secret_ = secret_ or secret("backchannel")
        sig = sig or hmac.new(secret_.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return self.client.post("/flockara/backchannel", content=raw,
                                headers={"x-flockara-timestamp": ts, "x-flockara-signature": sig})

    def test_signature_is_required_and_stale_or_wrong_ones_are_refused(self):
        self.assertEqual(self.call({"action": "revoke", "user": "x"}).status_code, 200)
        self.assertEqual(self.call({"action": "revoke", "user": "x"}, secret_="z" * 64).status_code, 401)
        self.assertEqual(self.call({"action": "revoke", "user": "x"}, ts=str(int(time.time()) - 600)).status_code, 401)
        self.assertEqual(self.call({"action": "revoke", "user": "x"}, sig="0" * 64).status_code, 401)
        self.assertEqual(self.client.post("/flockara/backchannel", content=b"{}").status_code, 401)

    def test_purpose_secrets_are_not_interchangeable(self):
        self.assertEqual(self.call({"action": "revoke", "user": "x"}, secret_=secret("client:jobportal")).status_code, 401)

    def test_delete_only_removes_flockara_created_non_admin_accounts(self):
        self.legacy("real", "real-pass-123", email="r@example.com")
        self.legacy("boss", "boss-pass-123", email="b@example.com", admin=True)
        c = self.conn(); accounts.create_managed(c, "fk-abc", email="a@example.com", label="A"); c.close()
        self.call({"action": "delete", "user": "real"})
        self.call({"action": "delete", "user": "boss"})
        self.call({"action": "delete", "user": "fk-abc"})
        c = self.conn()
        left = {r["slug"] for r in c.execute("SELECT slug FROM users")}
        c.close()
        self.assertEqual(left, {"real", "boss"})

    def test_job_status_updates_are_validated_and_scoped(self):
        self.legacy("real", "real-pass-123")
        good = {"action": "job_status", "user": {"user": "real", "posting": 7, "status": "tailoring"}}
        self.assertEqual(self.call(good).status_code, 200)
        c = self.conn(); self.assertEqual(fk.job_statuses(c, "real", [7]), {7: "tailoring"}); c.close()
        self.call({**good, "user": {"user": "real", "posting": 7, "status": "ready"}})
        c = self.conn(); self.assertEqual(fk.job_statuses(c, "real", [7]), {7: "ready"}); c.close()
        for bad in ({"user": "real", "posting": 7, "status": "hacked"}, {"user": "ghost", "posting": 7, "status": "ready"}, {"user": "real", "posting": "x", "status": "ready"}):
            self.assertEqual(self.call({"action": "job_status", "user": bad}).status_code, 400)
        self.call({"action": "job_status", "user": {"user": "real", "posting": 7, "status": "removed"}})
        c = self.conn(); self.assertEqual(fk.job_statuses(c, "real", [7]), {}); c.close()

    def test_unknown_action_is_a_400(self):
        self.assertEqual(self.call({"action": "explode", "user": "x"}).status_code, 400)


class TailorHandoff(Base):
    def setUp(self):
        super().setUp()
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,application_queue=on"
        self.legacy("real", "real-pass-123")
        self.c = self.fresh()
        self.c.post("/login", data={"identifier": "real", "password": "real-pass-123"})
        conn = self.conn()
        conn.execute("INSERT INTO postings (id, source_ats, board_token, external_id, title, company_name, locations, workplace_type, "
                     "description_html, apply_url, first_seen_at, last_seen_at, content_hash) VALUES (7, 'greenhouse', 'acme', 'g-9', "
                     "'Backend Engineer', 'Acme', '[\"Remote\"]', 'remote', '<p>Build <b>things</b></p><script>x</script>', "
                     "'https://boards.greenhouse.io/acme/jobs/9', 'x', 'x', 'h')")
        conn.commit(); conn.close()
        self.sent = []
        self.answer = (200, {"intake_id": "in_1", "url": "https://flockara.com/workspace/intake/in_1"})
        self._orig_post = flockara_web._post_json
        flockara_web._post_json = lambda url, headers, body: (self.sent.append((url, headers, body)) or self.answer)

    def tearDown(self):
        flockara_web._post_json = self._orig_post
        super().tearDown()

    def test_button_shows_on_cards_and_detail_only_when_enabled(self):
        self.assertIn("Tailor and add to queue", self.c.get("/job/7").text)
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertNotIn("Tailor and add to queue", self.c.get("/job/7").text)

    def test_signed_hand_off_then_redirect_to_flockara_confirm_page(self):
        r = self.c.post("/workspace/tailor", data={"posting_id": 7})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "https://flockara.com/workspace/intake/in_1"))
        url, headers, body = self.sent[0]
        self.assertTrue(url.endswith("/api/workspace/intake"))
        payload = json.loads(body)
        self.assertEqual(payload["legacy_user_id"], "real")
        self.assertEqual(payload["job"]["ats_provider"], "greenhouse")
        self.assertEqual(payload["job"]["source_url"], "https://boards.greenhouse.io/acme/jobs/9")
        expected = hmac.new(secret("workspace").encode(), headers["x-flockara-timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-flockara-signature"], expected)

    def test_needs_a_session_and_the_flag(self):
        self.assertEqual(self.fresh().post("/workspace/tailor", data={"posting_id": 7}).status_code, 401)   # no session
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertEqual(self.c.post("/workspace/tailor", data={"posting_id": 7}).status_code, 404)
        self.assertEqual(self.sent, [])

    def test_unlinked_user_is_told_to_connect_first(self):
        self.answer = (403, {"error": "not_linked"})
        r = self.c.post("/workspace/tailor", data={"posting_id": 7})
        self.assertEqual(r.status_code, 403); self.assertIn("Connect a Flockara account first", r.text)

    def test_redirect_target_is_validated_never_an_open_redirect(self):
        for evil in ("https://evil.example/workspace/intake/x", "https://flockara.com.evil.example/workspace/intake/x", "//evil.example", "https://flockara.com/other"):
            self.answer = (200, {"url": evil})
            r = self.c.post("/workspace/tailor", data={"posting_id": 7})
            self.assertEqual(r.status_code, 502, evil)

    def test_flockara_down_is_a_friendly_error(self):
        flockara_web._post_json = lambda *a: (_ for _ in ()).throw(RuntimeError("connection refused 10.0.0.1"))
        r = self.c.post("/workspace/tailor", data={"posting_id": 7})
        self.assertEqual(r.status_code, 502); self.assertNotIn("10.0.0.1", r.text)

    def test_missing_posting(self):
        self.assertEqual(self.c.post("/workspace/tailor", data={"posting_id": 999}).status_code, 404)

    def add_postings(self, *ids):
        conn = self.conn()
        for i in ids:
            conn.execute("INSERT INTO postings (id, source_ats, board_token, external_id, title, company_name, locations, description_html, apply_url, "
                         "first_seen_at, last_seen_at, content_hash) VALUES (?, 'greenhouse', 'acme', ?, ?, 'Acme', '[]', '<p>x</p>', ?, 'x', 'x', 'h')",
                         (i, f"ext-{i}", f"Role {i}", f"https://boards.greenhouse.io/acme/jobs/{i}"))
        conn.commit(); conn.close()

    def status_of(self, *ids):
        conn = self.conn()
        try:
            return fk.job_statuses(conn, "real", list(ids))
        finally:
            conn.close()

    def test_several_selected_jobs_go_in_one_hand_off(self):
        self.add_postings(8, 9)
        self.answer = (200, {"url": "https://flockara.com/workspace/intake/bulk?ids=in_1,in_2"})
        r = self.c.post("/workspace/tailor", data={"ids": ["7", "8", "9"]})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "https://flockara.com/workspace/intake/bulk?ids=in_1,in_2"))
        self.assertEqual(len(self.sent), 1)
        payload = json.loads(self.sent[0][2])
        self.assertEqual(len(payload["jobs"]), 3); self.assertNotIn("job", payload)
        self.assertEqual([j["source_ref"] for j in payload["jobs"]], ["7", "8", "9"])

    def test_sent_jobs_are_marked_sent_and_downloaded_only_after_flockara_accepts(self):
        self.add_postings(8)
        self.answer = (502, {})
        self.c.post("/workspace/tailor", data={"ids": ["7", "8"]})
        self.assertEqual(self.status_of(7, 8), {})
        conn = self.conn(); self.assertEqual(len(downloads_mod.downloaded_ids(conn, "real", [7, 8])), 0); conn.close()
        self.answer = (200, {"url": "https://flockara.com/workspace/intake/bulk?ids=a,b"})
        self.c.post("/workspace/tailor", data={"ids": ["7", "8"]})
        self.assertEqual(self.status_of(7, 8), {7: "sent", 8: "sent"})
        conn = self.conn(); self.assertEqual(downloads_mod.downloaded_ids(conn, "real", [7, 8]), {7, 8}); conn.close()

    def test_the_badge_shows_on_the_job_and_in_its_drawer(self):
        self.answer = (200, {"url": "https://flockara.com/workspace/intake/in_1"})
        self.c.post("/workspace/tailor", data={"posting_id": 7})
        self.assertIn("Sent to Tailorbird", self.c.get("/job/7").text)
        conn = self.conn(); fk.set_job_status(conn, "real", 7, "ready"); conn.close()
        self.assertIn("Tailored", self.c.get("/job/7").text)

    def test_bulk_limits_and_bad_input(self):
        for data in ({}, {"ids": ["abc"]}, {"ids": [str(i) for i in range(1, fk.MAX_BULK + 2)]}):
            self.assertEqual(self.c.post("/workspace/tailor", data=data).status_code, 400)
        self.assertEqual(self.sent, [])

    def test_the_bulk_button_shows_only_when_enabled(self):
        self.assertIn("Tailor selected in Tailorbird", self.c.get("/jobs").text)
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on"
        self.assertNotIn("Tailor selected in Tailorbird", self.c.get("/jobs").text)


class Migration(unittest.TestCase):
    def test_additive_columns_are_added_to_an_old_database_without_touching_rows(self):
        import sqlite3
        p = Path(tempfile.mkdtemp()) / "old.db"
        c = sqlite3.connect(p)
        c.executescript("""CREATE TABLE users (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, username TEXT NOT NULL,
            email TEXT NOT NULL DEFAULT '', label TEXT NOT NULL, salt_b64 TEXT NOT NULL, password_hash_b64 TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_login_at TEXT, auth_version INTEGER NOT NULL DEFAULT 0);
            INSERT INTO users (slug, username, label, salt_b64, password_hash_b64, created_at) VALUES ('old','old','Old','s','h','2026');""")
        c.commit(); c.close()
        db.init_db(p); db.init_db(p)
        c = db.connect(p)
        row = c.execute("SELECT slug, flockara_managed, flockara_sso_epoch FROM users").fetchone()
        c.close()
        self.assertEqual(tuple(row), ("old", 0, 0))


if __name__ == "__main__":
    unittest.main()


class FlagsMatchTailorbird(Base):
    """"internal" here used to mean only the 7 day preview cookie, so fit chips
    vanished on a new browser even for the owner, and pct:N below 100 read as off
    (owner report, 2026-09-26). Flockara now decides which flags are on for a
    signed in identity, by its immutable id, and sends the list with the token;
    it lives only in the signed one hour session. No email is ever mapped to an
    authorization here."""

    def callback(self, client, q):
        return client.get("/auth/flockara/callback?" + urlencode({"code": "abc", "state": q["state"][0]}))

    def sso(self, flags=None, sub="fid_1", **over):
        c = self.fresh()
        _r, q = self.start(c)
        claims = self.claims(q, sub=sub, **over)
        if flags is not None:
            claims["flags"] = flags
        self.exchange_answer = claims
        self.assertEqual(self.callback(c, q).status_code, 303)
        return c

    def viewer(self, client):
        """The flag check exactly as a page request makes it."""
        from types import SimpleNamespace
        token = client.cookies.get("job_portal_session")
        c = self.conn()
        try:
            sess = web.sessions.read(SimpleNamespace(cookies={"job_portal_session": token}), c)
        finally:
            c.close()
        return SimpleNamespace(cookies={}, state=SimpleNamespace(session=sess))

    def test_flockara_decides_and_the_grant_rides_in_the_signed_session(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,fit_intelligence=internal"
        granted = self.sso(flags=["unified_identity", "fit_intelligence"])
        self.assertEqual(self.cookie_payload_of(granted)["ff"], ["unified_identity", "fit_intelligence"])
        self.assertTrue(fk.viewer_flag("fit_intelligence", self.viewer(granted)))
        other = self.sso(flags=["unified_identity"], sub="fid_2", legacy_user_id="fk-other")
        self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(other)))

    def test_an_email_never_grants_anything(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,fit_intelligence=internal"
        os.environ["FLOCKARA_INTERNAL_EMAILS"] = "owner@example.com"
        try:
            c = self.sso(flags=["unified_identity"], email="owner@example.com")
            self.assertNotIn("fe", self.cookie_payload_of(c))
            self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(c)))
            self.legacy("copycat", "copy-pass-123", email="owner@example.com")
            lc = self.fresh(); lc.post("/login", data={"identifier": "copycat", "password": "copy-pass-123"})
            self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(lc)))
        finally:
            os.environ.pop("FLOCKARA_INTERNAL_EMAILS", None)

    def test_switching_a_flag_off_wins_over_a_grant(self):
        c = self.sso(flags=["unified_identity", "fit_intelligence"])
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,fit_intelligence=off"
        self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(c)))

    def test_the_grant_expires_with_the_one_hour_session(self):
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,fit_intelligence=internal"
        c = self.sso(flags=["unified_identity", "fit_intelligence"])
        orig = time.time
        time.time = lambda: orig() + auth.SSO_MAX_AGE + 5
        try:
            self.assertIsNone(self.viewer(c).state.session)
        finally:
            time.time = orig

    def test_internal_includes_job_portal_admins(self):
        os.environ["FLOCKARA_FLAGS"] = "fit_intelligence=internal"
        self.legacy("boss", "boss-pass-123", admin=True)
        c = self.fresh(); c.post("/login", data={"identifier": "boss", "password": "boss-pass-123"})
        self.assertTrue(fk.viewer_flag("fit_intelligence", self.viewer(c)))
        self.legacy("plain", "plain-pass-123", email="p@example.com")
        c = self.fresh(); c.post("/login", data={"identifier": "plain", "password": "plain-pass-123"})
        self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(c)))

    def test_percentages_follow_the_grant_and_bucket_like_tailorbird_without_one(self):
        import hashlib as _h
        os.environ["FLOCKARA_FLAGS"] = "unified_identity=on,fit_intelligence=pct:50"
        self.assertTrue(fk.viewer_flag("fit_intelligence", self.viewer(self.sso(flags=["unified_identity", "fit_intelligence"]))))
        self.assertFalse(fk.viewer_flag("fit_intelligence", self.viewer(self.sso(flags=["unified_identity"], sub="fid_9",
                                                                                  legacy_user_id="fk-nine"))))
        for n in range(40):
            iid = f"fid_{n}"
            expected = int(_h.sha256(f"fit_intelligence:{iid}".encode()).hexdigest()[:8], 16) % 100 < 50
            self.assertEqual(fk.flag_enabled("fit_intelligence", {}, identity_id=iid), expected)
        self.assertFalse(fk.flag_enabled("fit_intelligence", {}))   # anonymous: preview cookie only

    def cookie_payload_of(self, client):
        return web.sessions._serializer.loads(client.cookies.get("job_portal_session"), salt="js-session")


class VersionEndpoint(Base):
    def test_signed_only_and_reports_commit_and_engine(self):
        self.assertEqual(self.client.post("/flockara/version", content=b"{}").status_code, 401)
        body = b'{"version": true}'
        r = self.client.post("/flockara/version", content=body, headers=fk.sign_body(secret("fit"), body))
        self.assertEqual(r.status_code, 200)
        data = r.json()
        from job_portal.matching import engine_v2
        self.assertEqual(data["engine_version"], engine_v2.engine_version_string())
        self.assertEqual(len(data["commit"]), 40)
        self.assertEqual(data["problems"], [])
        wrong = fk.sign_body(secret("backchannel"), body)                  # another purpose's secret
        self.assertEqual(self.client.post("/flockara/version", content=body, headers=wrong).status_code, 401)
