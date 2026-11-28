"""Discovery reads every page of the crawl index and finds Workday; sync sweeps
boards in parallel without ever sending one host two requests at once (owner
request, 2026-09-26: more job sources). Stdlib unittest, a temporary SQLite
database, fake connectors and a fake index; nothing leaves the machine.

    ./venv/bin/python -m unittest job_portal.tests.test_discovery_sync
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from job_portal import config, db, sync
from job_portal.connectors import CONNECTORS
from job_portal.connectors.base import BoardInfo
from job_portal.discovery import commoncrawl as cc
from job_portal.models import JobPosting
from job_portal.store import upsert_board

LOG = logging.getLogger("test")


class WorkdayUrls(unittest.TestCase):
    def test_tenant_datacenter_and_site_come_from_the_url(self):
        t = cc._token_from_url
        self.assertEqual(t("https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced/job/San-Jose/X_R1"),
                         ("workday", "adobe.wd5:external_experienced"))
        self.assertEqual(t("https://3m.wd1.myworkdayjobs.com/Search"), ("workday", "3m.wd1:Search"))
        self.assertEqual(t("https://acme.wd103.myworkdayjobs.com/fr/Careers/details"), ("workday", "acme.wd103:Careers"))

    def test_internal_sites_locales_and_infrastructure_are_skipped(self):
        t = cc._token_from_url
        for url in ("https://acme.wd1.myworkdayjobs.com/robots.txt", "https://acme.wd1.myworkdayjobs.com/en-US",
                    "https://acme.wd1.myworkdayjobs.com/Acme_Internal_Careers", "https://acme.wd1.myworkdayjobs.com/wday/cxs/x",
                    "https://www.myworkdayjobs.com/Careers", "https://acme.myworkdayjobs.com/Careers"):
            self.assertIsNone(t(url), url)

    def test_other_hosts_still_parse(self):
        self.assertEqual(cc._token_from_url("https://job-boards.greenhouse.io/zillow/jobs/1"), ("greenhouse", "zillow"))
        self.assertEqual(cc._token_from_url("https://jobs-acme.icims.com/jobs/1"), ("icims", "jobs-acme"))


class _Resp:
    def __init__(self, body):
        self.body = body.encode()


class FakeIndex:
    """The CDX API's shape: showNumPages, then one page of JSON lines per call.
    Sorted by URL, so page 0 holds the start of the alphabet."""

    def __init__(self, urls_by_query, per_page=2, fail_pages=()):
        self.urls, self.per_page, self.fail_pages, self.calls = urls_by_query, per_page, set(fail_pages), []

    def get(self, url, params=None, conditional=True):
        self.calls.append((url, dict(params or {})))
        if url.endswith("collinfo.json"):
            return _Resp(json.dumps([{"id": "CC-MAIN-2026-39"}, {"id": "CC-MAIN-2026-34"}, {"id": "CC-MAIN-2026-30"}]))
        urls = sorted(self.urls.get(params["url"], []))
        pages = [urls[i:i + self.per_page] for i in range(0, len(urls), self.per_page)]
        if params.get("showNumPages"):
            return _Resp(json.dumps({"pages": len(pages), "pageSize": 5, "blocks": len(pages)}))
        page = params["page"]
        if (params["url"], page) in self.fail_pages:
            from job_portal.http import FetchError
            raise FetchError("502")
        return _Resp("\n".join(json.dumps({"url": u}) for u in pages[page]))


class ReadsEveryPage(unittest.TestCase):
    def test_tokens_past_the_first_page_are_found(self):
        gh = [f"https://job-boards.greenhouse.io/{name}/jobs/1" for name in ("acme", "bolt", "stripe", "zillow")]
        wd = ["https://adobe.wd5.myworkdayjobs.com/en-US/external/job/1", "https://walmart.wd5.myworkdayjobs.com/WalmartExternal"]
        idx = FakeIndex({"job-boards.greenhouse.io/*": gh, "myworkdayjobs.com": wd})
        out = cc.candidate_tokens(idx, LOG, "CC-MAIN-2026-39", 0, {"greenhouse", "workday"})
        self.assertEqual(out["greenhouse"], {"acme", "bolt", "stripe", "zillow"})   # z is on the last page
        self.assertEqual(out["workday"], {"adobe.wd5:external", "walmart.wd5:WalmartExternal"})

    def test_a_dropped_page_loses_only_that_page(self):
        gh = [f"https://job-boards.greenhouse.io/{n}/jobs/1" for n in ("a1", "a2", "m1", "m2", "z1")]
        idx = FakeIndex({"job-boards.greenhouse.io/*": gh}, fail_pages={("job-boards.greenhouse.io/*", 1)})
        out = cc.candidate_tokens(idx, LOG, "CC-MAIN-2026-39", 0, {"greenhouse"})
        self.assertEqual(out["greenhouse"], {"a1", "a2", "z1"})

    def test_an_open_circuit_is_waited_out_not_the_end_of_the_run(self):
        # 2026-10-05: one 504 opened the circuit and every later query failed at once (82 boards instead of ~12,000).
        from job_portal.http import CircuitOpen
        gh = [f"https://job-boards.greenhouse.io/{n}/jobs/1" for n in ("a1", "b1")]
        lv = ["https://jobs.lever.co/acme/1"]
        idx = FakeIndex({"job-boards.greenhouse.io/*": gh, "jobs.lever.co/*": lv})
        state = {"open": 2, "waited": 0}
        real_get = idx.get
        def get(url, params=None, conditional=True):
            if not url.endswith("collinfo.json") and state["open"]:
                state["open"] -= 1
                raise CircuitOpen("circuit open for index.commoncrawl.org")
            return real_get(url, params, conditional)
        idx.get, idx.cooldown_left = get, lambda: 30.0
        old_sleep = cc._sleep
        cc._sleep = lambda s: state.__setitem__("waited", state["waited"] + s)
        try:
            out = cc.candidate_tokens(idx, LOG, "CC-MAIN-2026-39", 0, {"greenhouse", "lever"})
        finally:
            cc._sleep = old_sleep
        self.assertEqual(out["greenhouse"], {"a1", "b1"})
        self.assertEqual(out["lever"], {"acme"})
        self.assertEqual(state["waited"], 62)                      # two waits of cooldown + 1 second

    def test_waiting_stops_when_the_budget_is_spent(self):
        from job_portal.http import CircuitOpen
        idx = FakeIndex({"job-boards.greenhouse.io/*": ["https://job-boards.greenhouse.io/a1/jobs/1"]})
        def get(url, params=None, conditional=True):
            raise CircuitOpen("circuit open")
        idx.get, idx.cooldown_left = get, lambda: 5000.0       # longer than the whole budget: give up, do not hang
        old_sleep = cc._sleep
        cc._sleep = lambda s: self.fail("must not wait past the budget")
        try:
            self.assertEqual(cc.candidate_tokens(idx, LOG, "CC-MAIN-2026-39", 0, {"greenhouse"}), {})
        finally:
            cc._sleep = old_sleep

    def test_auto_takes_the_newest_crawls(self):
        idx = FakeIndex({})
        self.assertEqual(cc.resolve_indexes(idx, LOG, "auto"), ["CC-MAIN-2026-39", "CC-MAIN-2026-34"])
        self.assertEqual(cc.resolve_indexes(idx, LOG, "auto:3"), ["CC-MAIN-2026-39", "CC-MAIN-2026-34", "CC-MAIN-2026-30"])
        self.assertEqual(cc.resolve_indexes(idx, LOG, "CC-MAIN-2024-51"), ["CC-MAIN-2024-51"])


class _DBCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = replace(config.load(), db_path=self.tmp / "t.db", host_min_interval=0.5)
        db.init_db(self.cfg.db_path)
        self.conn = db.connect(self.cfg.db_path)
        self._orig = dict(CONNECTORS)

    def tearDown(self):
        CONNECTORS.clear(); CONNECTORS.update(self._orig)
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def board(self, ats, token, jobs=3):
        from job_portal.db import transaction
        with transaction(self.conn):
            upsert_board(self.conn, ats, token, BoardInfo(token=token, canonical_url="https://x", company_name=token, job_count=jobs),
                         discovered_via="test")


class DiscoveryCap(_DBCase):
    def test_new_candidates_are_capped_and_not_taken_alphabetically(self):
        from job_portal import discovery

        class Verify:
            ats = "greenhouse"
            seen: list = []

            def verify(self, http, token):
                self.seen.append(token)
                return BoardInfo(token=token, canonical_url="https://x", company_name=token, job_count=1)

        v = Verify()
        CONNECTORS["greenhouse"] = v
        self.board("greenhouse", "known-board")
        names = [f"{chr(97 + i)}{j}" for i in range(26) for j in range(4)]       # a0..z3
        orig = discovery.candidate_tokens
        discovery.candidate_tokens = lambda *a, **k: {"greenhouse": set(names)}
        try:
            cfg = replace(self.cfg, discovery_new_per_run=20)
            stats = discovery.run_discovery(cfg, self.conn, LOG)
        finally:
            discovery.candidate_tokens = orig
        new = [t for t in v.seen if t != "known-board"]
        self.assertIn("known-board", v.seen)                    # known boards are always re-verified
        self.assertEqual(len(new), 20)
        self.assertEqual(stats["boards_new_deferred"], len(names) - 20)
        self.assertGreater(len({t[0] for t in new}), 8)         # spread across the alphabet, not a0..e3


class ParallelSync(_DBCase):
    def fake(self, ats, log):
        lock = threading.Lock()

        class Fake:
            def __init__(self):
                self.ats = ats

            def list_postings(self, http, token, skip_detail):
                host = token.split(":", 1)[0] if ats == "workday" else (ats if ats not in ("workday", "icims") else token)
                with lock:
                    log["active"].setdefault(host, 0)
                    log["active"][host] += 1
                    log["max_same_host"] = max(log["max_same_host"], log["active"][host])
                    log["threads"].add(threading.current_thread().name)
                time.sleep(0.08)
                with lock:
                    log["active"][host] -= 1
                for n in range(3):
                    yield JobPosting(source_ats=ats, board_token=token, external_id=f"{token}-{n}", title=f"Role {n}",
                                     company_name=token, description_text="Work.", posted_at="2026-09-20T00:00:00Z",
                                     updated_at="2026-09-20T00:00:00Z")
        return Fake()

    def setup_boards(self, log):
        for ats in ("greenhouse", "lever", "workday", "icims"):
            CONNECTORS[ats] = self.fake(ats, log)
        for n in range(4):
            self.board("greenhouse", f"gh{n}"); self.board("lever", f"lv{n}"); self.board("icims", f"ic{n}")
        for tenant in ("adobe.wd5", "walmart.wd5", "acme.wd1"):
            for site in ("External", "Campus"):
                self.board("workday", f"{tenant}:{site}")

    def snapshot(self):
        return sorted(tuple(r) for r in self.conn.execute(
            "SELECT source_ats, board_token, external_id, status FROM postings ORDER BY 1, 2, 3"))

    def test_parallel_matches_sequential_and_no_host_is_hit_twice_at_once(self):
        log = {"active": {}, "max_same_host": 0, "threads": set()}
        self.setup_boards(log)
        stats = sync.run_sync(replace(self.cfg, sync_workers=16, sync_tenant_shards=3), self.conn, LOG)
        parallel = self.snapshot()
        self.assertEqual(stats["boards_ok"], 18)
        self.assertEqual(stats["postings_new"], 54)
        self.assertEqual(log["max_same_host"], 1)               # politeness is per host, as before
        self.assertGreater(len(log["threads"]), 2)              # and it really ran in parallel

        self.conn.execute("DELETE FROM postings"); self.conn.commit()
        log2 = {"active": {}, "max_same_host": 0, "threads": set()}
        for ats in ("greenhouse", "lever", "workday", "icims"):
            CONNECTORS[ats] = self.fake(ats, log2)
        stats2 = sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(self.snapshot(), parallel)
        self.assertEqual(stats2["postings_new"], 54)
        self.assertEqual(len(log2["threads"]), 1)

    def test_one_tenants_sites_share_a_group(self):
        boards = [{"ats": "workday", "token": f"adobe.wd5:{s}"} for s in ("A", "B", "C")] + \
                 [{"ats": "greenhouse", "token": "x"}, {"ats": "greenhouse", "token": "y"}]
        groups = sync._groups(boards, 4)
        adobe = [g for g in groups if g[0]["ats"] == "workday"]
        self.assertEqual(len(adobe), 1)
        self.assertEqual(len(adobe[0]), 3)
        self.assertEqual(len([g for g in groups if g[0]["ats"] == "greenhouse"]), 1)


if __name__ == "__main__":
    unittest.main()


class ListingCap(_DBCase):
    """2026-09-27: a Workday board bigger than the connector's 2,000 posting walk
    was flagged suspect_partial every day. At the cap it is held, not flagged; a
    short list below the cap is still flagged, as before."""

    def connector(self, n, cap):
        class Fake:
            ats = "workday"
            listing_cap = cap

            def list_postings(self, http, token, skip_detail):
                for i in range(n):
                    yield JobPosting(source_ats="workday", board_token=token, external_id=f"{token}-{i}", title="Role",
                                     company_name="Big", description_text="Work.", posted_at="2026-09-20T00:00:00Z",
                                     updated_at="2026-09-20T00:00:00Z")
        return Fake()

    def board_row(self, token):
        return self.conn.execute("SELECT job_count, sweep_status FROM boards WHERE token = ?", (token,)).fetchone()

    def test_at_the_cap_closures_are_held_without_a_flag(self):
        self.board("workday", "big.wd5:Ext", jobs=12680)
        CONNECTORS["workday"] = self.connector(5, cap=5)
        stats = sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        row = self.board_row("big.wd5:Ext")
        self.assertIsNone(row["sweep_status"])
        self.assertEqual(row["job_count"], 12680)           # the trusted count is kept
        self.assertEqual(stats["postings_closed"], 0)
        self.assertEqual(stats.get("boards_suspect_partial", 0), 0)

    def test_below_the_cap_a_short_list_is_still_suspect(self):
        self.board("workday", "odd.wd5:Ext", jobs=500)
        self.conn.execute("UPDATE boards SET last_observed_count = 500 WHERE token = 'odd.wd5:Ext'")  # swept before
        self.conn.commit()
        CONNECTORS["workday"] = self.connector(5, cap=2000)
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(self.board_row("odd.wd5:Ext")["sweep_status"], "suspect_partial")


class CapReportedByTheConnector(ListingCap):
    """2026-09-29: Lowe's came back with 1,999 of a 2,000 walk (one listing had no
    usable id), so counting against the cap missed it. The connector now says."""

    def test_the_connector_saying_capped_wins_over_the_count(self):
        self.board("workday", "lowes.wd5:Ext", jobs=12609)
        fake = self.connector(4, cap=5)                 # 4 seen, under the cap of 5
        fake.listing_capped = lambda token: True
        CONNECTORS["workday"] = fake
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertIsNone(self.board_row("lowes.wd5:Ext")["sweep_status"])

    def test_the_real_connectors_report_it(self):
        from job_portal.connectors import icims, smartrecruiters, workday
        for mod in (workday, smartrecruiters, icims):
            self.assertTrue(callable(getattr(mod.CONNECTOR, "listing_capped", None)), mod.__name__)
            mod._CAPPED.add("x-token")
            self.assertTrue(mod.CONNECTOR.listing_capped("x-token"))
            mod._CAPPED.discard("x-token")


class CircuitWait(_DBCase):
    """2026-09-28: one SmartRecruiters hiccup opened the host's circuit breaker and
    every later board on that host failed in the same second (76 boards)."""

    def fake(self, fail_first: set, always: bool = False):
        from job_portal.http import CircuitOpen
        calls = {}

        class Fake:
            ats = "greenhouse"

            def list_postings(self, http, token, skip_detail):
                calls[token] = calls.get(token, 0) + 1
                if always or (token in fail_first and calls[token] == 1):
                    raise CircuitOpen("circuit open for boards-api.greenhouse.io")
                yield JobPosting(source_ats="greenhouse", board_token=token, external_id=f"{token}-1", title="Role",
                                 company_name=token, description_text="Work.", posted_at="2026-09-20T00:00:00Z",
                                 updated_at="2026-09-20T00:00:00Z")
        return Fake(), calls

    def setUp(self):
        super().setUp()
        self.sleeps = []
        self._sleep = sync.time.sleep
        sync.time.sleep = lambda s: self.sleeps.append(s)

    def tearDown(self):
        sync.time.sleep = self._sleep
        super().tearDown()

    def test_a_board_hitting_an_open_circuit_is_retried_after_the_pause(self):
        for t in ("a", "b", "c"):
            self.board("greenhouse", t)
        CONNECTORS["greenhouse"], calls = self.fake({"b"})
        stats = sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(stats["boards_failed"], 0)
        self.assertEqual(stats["boards_ok"], 3)
        self.assertEqual(calls["b"], 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_a_host_that_stays_down_costs_at_most_three_waits(self):
        for t in "abcdefg":
            self.board("greenhouse", t)
        CONNECTORS["greenhouse"], _calls = self.fake(set(), always=True)
        stats = sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(stats["boards_failed"], 7)
        self.assertEqual(len(self.sleeps), sync.MAX_CIRCUIT_WAITS)


class RootCauses20260930(_DBCase):
    """Every sync since 2026-09-16 was recorded ok = 0 and health sat at DEGRADED.
    Causes: a board that 404s stayed active for eight more sweeps; any 404 failed
    the whole run; and discovery's advertised count (Workday over-reports it)
    became the baseline, so the next sweep looked short and was flagged."""

    def connector(self, ats, n=0, fail=None):
        class Fake:
            def list_postings(self, http, token, skip_detail):
                if fail is not None:
                    raise fail
                for i in range(n):
                    yield JobPosting(source_ats=ats, board_token=token, external_id=f"{token}-{i}", title="Role",
                                     company_name=token, description_text="Work.", posted_at="2026-09-20T00:00:00Z",
                                     updated_at="2026-09-20T00:00:00Z")
        f = Fake(); f.ats = ats
        return f

    def row(self, token):
        return self.conn.execute("SELECT * FROM boards WHERE token = ?", (token,)).fetchone()

    def last_run_ok(self):
        return self.conn.execute("SELECT ok FROM runs ORDER BY id DESC LIMIT 1").fetchone()["ok"]

    def test_a_board_404ing_twice_is_retired_and_the_run_is_still_ok(self):
        from job_portal.http import NotFound
        self.board("greenhouse", "gone"); self.board("greenhouse", "live")
        cfg = replace(self.cfg, sync_workers=1)
        CONNECTORS["greenhouse"] = self.connector("greenhouse", 2)
        sync.run_sync(cfg, self.conn, LOG)                       # both fine, postings stored
        real = CONNECTORS["greenhouse"]

        class Split:
            ats = "greenhouse"
            def list_postings(self, http, token, skip_detail):
                if token == "gone":
                    raise NotFound("GET https://boards-api.greenhouse.io/v1/boards/gone/jobs: HTTP 404")
                yield from real.list_postings(http, token, skip_detail)
        CONNECTORS["greenhouse"] = Split()
        sync.run_sync(cfg, self.conn, LOG)                       # first strike
        self.assertEqual(self.row("gone")["active"], 1)
        self.assertEqual(self.last_run_ok(), 1)
        stats = sync.run_sync(cfg, self.conn, LOG)               # second strike: confirmed
        self.assertEqual(self.row("gone")["active"], 0)
        self.assertEqual(stats["postings_closed"], 2)
        self.assertEqual(self.last_run_ok(), 1)

    def test_any_other_board_failure_still_fails_the_run(self):
        self.board("greenhouse", "flaky")
        CONNECTORS["greenhouse"] = self.connector("greenhouse", fail=RuntimeError("parser broke"))
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(self.last_run_ok(), 0)

    def test_a_first_sweep_under_the_advertised_count_is_not_suspect(self):
        self.board("workday", "new.wd1:Ext", jobs=41)            # discovery's advertised total
        CONNECTORS["workday"] = self.connector("workday", 19)
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        r = self.row("new.wd1:Ext")
        self.assertIsNone(r["sweep_status"])
        self.assertEqual(r["job_count"], 19)                     # the sweep's count is the baseline now

    def test_discovery_does_not_overwrite_a_swept_baseline(self):
        self.board("workday", "b.wd1:Ext", jobs=41)
        CONNECTORS["workday"] = self.connector("workday", 19)
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.board("workday", "b.wd1:Ext", jobs=41)              # discovery verifies it again
        self.assertEqual(self.row("b.wd1:Ext")["job_count"], 19)
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertIsNone(self.row("b.wd1:Ext")["sweep_status"])

    def test_a_retired_board_that_comes_back_is_reactivated_by_discovery(self):
        self.board("greenhouse", "back")
        self.conn.execute("UPDATE boards SET active = 0, consecutive_failures = 2 WHERE token = 'back'")
        self.conn.commit()
        self.board("greenhouse", "back")
        r = self.row("back")
        self.assertEqual((r["active"], r["consecutive_failures"]), (1, 0))


class ReviewFindings20260930(RootCauses20260930):
    """Found by review of 6f6e27e before its first live run."""

    def test_a_strike_is_forgotten_once_discovery_verifies_the_board(self):
        from job_portal.http import NotFound
        self.board("greenhouse", "blip")
        cfg = replace(self.cfg, sync_workers=1)
        CONNECTORS["greenhouse"] = self.connector("greenhouse", 2)
        sync.run_sync(cfg, self.conn, LOG)
        CONNECTORS["greenhouse"] = self.connector("greenhouse", fail=NotFound("GET x: HTTP 404"))
        sync.run_sync(cfg, self.conn, LOG)                       # strike one
        self.board("greenhouse", "blip")                         # discovery: alive again
        sync.run_sync(cfg, self.conn, LOG)                       # one 404 is only a first strike now
        self.assertEqual(self.row("blip")["active"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM postings WHERE status = 'open'").fetchone()["c"], 2)

    def test_a_retired_suspect_board_does_not_keep_health_degraded(self):
        from job_portal import health
        from job_portal.http import NotFound
        for t in "abcde":
            self.board("greenhouse", t)
        self.conn.execute("UPDATE boards SET sweep_status = 'suspect_partial', last_failure_kind = 'not_found'")
        self.conn.commit()
        CONNECTORS["greenhouse"] = self.connector("greenhouse", fail=NotFound("GET x: HTTP 404"))
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.assertEqual(health._check_boards(self.conn)["suspect_partial"], 0)

    def test_a_deleted_workday_tenant_counts_as_gone(self):
        from job_portal.connectors import workday
        from job_portal.http import FetchError, NotFound

        class Http:
            def post_json(self, url, body):
                raise FetchError(f"POST {url}: HTTP 422")
        with self.assertRaises(NotFound):
            list(workday.CONNECTOR.list_postings(Http(), "gone.wd1:Ext"))

    def test_a_workday_422_past_the_first_page_is_still_a_failure(self):
        from job_portal.connectors import workday
        from job_portal.http import FetchError, NotFound
        calls = []

        class Http:
            def post_json(self, url, body):
                calls.append(body["offset"])
                if body["offset"] == 0:
                    class R:
                        def json(self_inner):
                            return {"total": 40, "jobPostings": [{"externalPath": f"/job/{i}"} for i in range(20)]}
                    return R()
                raise FetchError(f"POST {url}: HTTP 422")

            def get(self, url, **kw):
                raise FetchError("skip detail")
        with self.assertRaises(FetchError) as ctx:
            list(workday.CONNECTOR.list_postings(Http(), "x.wd1:Ext"))
        self.assertNotIsInstance(ctx.exception, NotFound)


class AuditFindings20260930(RootCauses20260930):
    """Found by the pipeline audit and data replay of 2026-09-30."""

    def test_a_still_listed_posting_that_is_not_refetched_is_not_purged(self):
        from job_portal.connectors.base import StillListed
        from job_portal.store import purge_stale
        self.board("greenhouse", "keep")
        cfg = replace(self.cfg, sync_workers=1)
        CONNECTORS["greenhouse"] = self.connector("greenhouse", 2)
        sync.run_sync(cfg, self.conn, LOG)
        self.conn.execute("UPDATE postings SET last_seen_at = '2026-01-01T00:00:00Z'")
        self.conn.commit()

        class Unchanged:
            ats = "greenhouse"
            def list_postings(self, http, token, skip_detail):
                for i in range(2):
                    yield StillListed(f"{token}-{i}")
        CONNECTORS["greenhouse"] = Unchanged()
        sync.run_sync(cfg, self.conn, LOG)
        self.assertEqual(purge_stale(self.conn, 7)["deleted"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM postings WHERE status = 'open'").fetchone()["c"], 2)

    def test_workday_stops_when_a_page_repeats(self):
        from job_portal.connectors import workday
        pages = {0: [f"/job/{i}" for i in range(20)], 20: ["/job/20"]}   # past the end: page 0 again

        class Http:
            def post_json(self, url, body):
                off = body["offset"]
                items = pages.get(off, pages[0])
                total = 21 if off == 0 else 0
                class R:
                    def json(self_inner):
                        return {"total": total, "jobPostings": [{"externalPath": p} for p in items]}
                return R()
        got = list(workday.CONNECTOR.list_postings(Http(), "x.wd1:Ext", skip_detail=lambda *a: True))
        self.assertEqual(len(got), 21)
        self.assertEqual(len({g.external_id for g in got}), 21)

    def test_an_icims_page_failure_fails_the_board_instead_of_truncating(self):
        from job_portal.connectors import icims
        from job_portal.http import FetchError, NotFound

        class Http:
            def get(self, url, **kw):
                raise FetchError(f"GET {url}: HTTP 503")
        with self.assertRaises(FetchError):
            list(icims.CONNECTOR.list_postings(Http(), "careers-x"))

        class Gone:
            def get(self, url, **kw):
                raise NotFound(f"GET {url}: HTTP 404")
        with self.assertRaises(NotFound):
            list(icims.CONNECTOR.list_postings(Gone(), "careers-x"))

    def test_discovery_skips_boards_the_sync_just_swept(self):
        from job_portal import discovery
        self.board("greenhouse", "fresh"); self.board("greenhouse", "failing")
        CONNECTORS["greenhouse"] = self.connector("greenhouse", 1)
        sync.run_sync(replace(self.cfg, sync_workers=1), self.conn, LOG)
        self.conn.execute("UPDATE boards SET consecutive_failures = 1 WHERE token = 'failing'")
        self.conn.commit()
        verified = []

        class Verify:
            ats = "greenhouse"
            def verify(self, http, token):
                verified.append(token)
                return BoardInfo(token=token, canonical_url="https://x", company_name=token, job_count=1)
        CONNECTORS["greenhouse"] = Verify()
        stats = discovery.run_discovery(self.cfg, self.conn, LOG, skip_common_crawl=True)
        self.assertEqual(verified, ["failing"])
        self.assertEqual(stats["boards_skipped_recently_swept"], 1)


class WorkdaySpellings(_DBCase):
    """2026-09-30: 81 Workday boards were stored twice, once per spelling."""

    def test_the_newer_spelling_is_retired_and_its_postings_closed(self):
        from job_portal.store import retire_case_duplicates
        self.board("workday", "goto.wd5:GoToCareers"); self.board("workday", "goto.wd5:gotocareers")
        self.conn.execute("INSERT INTO postings (source_ats, board_token, external_id, title, first_seen_at, last_seen_at,"
                          " content_hash, status) VALUES ('workday', 'goto.wd5:gotocareers', '/job/1', 'R', 'x', 'x', 'h', 'open')")
        self.conn.commit()
        self.assertEqual(retire_case_duplicates(self.conn), 1)
        rows = {r["token"]: r["active"] for r in self.conn.execute("SELECT token, active FROM boards")}
        self.assertEqual(rows, {"goto.wd5:GoToCareers": 1, "goto.wd5:gotocareers": 0})
        self.assertEqual(self.conn.execute("SELECT status FROM postings").fetchone()["status"], "closed")
        self.assertEqual(retire_case_duplicates(self.conn), 0)           # idempotent

    def test_discovery_verifies_one_spelling_only(self):
        from job_portal import discovery
        self.board("workday", "acme.wd1:Careers"); self.board("workday", "acme.wd1:careers")
        verified = []

        class Verify:
            ats = "workday"
            def verify(self, http, token):
                verified.append(token)
                return BoardInfo(token=token, canonical_url="https://x", company_name="Acme", job_count=1)
        CONNECTORS["workday"] = Verify()
        discovery.run_discovery(self.cfg, self.conn, LOG, skip_common_crawl=True)
        self.assertEqual(verified, ["acme.wd1:Careers"])
        self.assertEqual(self.conn.execute("SELECT active FROM boards WHERE token = 'acme.wd1:careers'").fetchone()["active"], 0)
