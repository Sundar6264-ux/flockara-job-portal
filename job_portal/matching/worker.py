"""One background worker thread that drains the `fit_operations` queue.

Same shape as `job_portal.web.Refresh`: a daemon thread, started lazily, that
does the slow work off the request path and records progress in SQLite so a
web request only ever starts or polls an operation, never runs an assessment
inline. A single worker is enough - the dashboard runs one uvicorn process
(no `--workers`), assessments are CPU-cheap (local rule matching, no network),
and `claim_next` is an atomic guarded UPDATE, so this stays correct if that
ever changes.

The worker also owns the retrieval index: it builds it once on first start if
empty, and refreshes it from `postings` on an interval and on demand (the
admin "Rebuild" button). `postings` is only ever read.
"""

from __future__ import annotations

import threading
import time

from .. import db
from ..util import setup_logging
from . import engine_v2, evidence, index, persistence, questions
from .schemas import POLICY_VERSION, RULE_ASSESSOR_VERSION, SCHEMA_VERSION  # noqa: F401 - legacy rows still carry them
from .textutil import normalize_ws

_POLL_SECONDS = 1.0
_INDEX_CHECK_SECONDS = 300  # how often, when idle, to look for a completed sync
_WORKER_NAME = "fit-worker-1"

_lock = threading.Lock()
_worker: "FitWorker | None" = None


class FitWorker:
    def __init__(self, db_path) -> None:
        self._db_path = db_path
        self._thread = threading.Thread(target=self._run, name=_WORKER_NAME, daemon=True)
        self._stop = threading.Event()
        self._refresh_requested = threading.Event()
        self.log = setup_logging("INFO", _log_path(db_path), console=False)
        self.started_at = time.time()
        self.last_index_refresh: float | None = None
        self.last_index_stats: dict | None = None
        self.index_refreshing = False
        self.last_error: str | None = None

    # -- lifecycle -----------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def request_index_refresh(self) -> None:
        self._refresh_requested.set()

    def status(self, conn) -> dict:
        st = persistence.index_status(conn)
        depth = conn.execute(
            "SELECT COUNT(*) c FROM fit_operations WHERE status IN ('queued','assessing')"
        ).fetchone()["c"]
        return {
            "index_count": st["count"],
            "index_last_build": st["last_build"],
            "queue_depth": depth,
            "index_refreshing": self.index_refreshing,
            "worker_alive": self._thread.is_alive(),
            "last_error": self.last_error,
        }

    # -- the loop ----------------------------------------------------

    def _run(self) -> None:
        conn = db.connect(self._db_path)
        try:
            persistence.init_schema(conn)
            requeued = persistence.reset_stuck_assessing(conn)
            if requeued:
                self.log.info("fit worker: requeued %d operations left assessing by a prior process", requeued)
            # No build on startup. If the index is empty, say so and wait for a
            # sync to complete (or an explicit `build-index` / admin rebuild).
            if persistence.index_status(conn)["count"] == 0:
                self.log.warning("fit index is empty; it will build after the next successful "
                                 "Job Portal sync, or run `python -m job_portal.matching build-index`")
            self._last_index_check = 0.0
            while not self._stop.is_set():
                did_work = self._drain_one(conn)
                now = time.time()
                if self._refresh_requested.is_set():
                    self._refresh_requested.clear()
                    self._refresh_index(conn)
                elif (now - self._last_index_check) > _INDEX_CHECK_SECONDS:
                    self._last_index_check = now
                    if persistence.sync_completed_since(conn, persistence.meta_get(conn, "last_build")):
                        self.log.info("fit worker: a Job Portal sync completed since the last index build; refreshing")
                        self._refresh_index(conn)
                if not did_work:
                    time.sleep(_POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - a dead worker must be visible, not silent
            self.last_error = repr(exc)
            self.log.exception("fit worker crashed")
        finally:
            conn.close()

    def _drain_one(self, conn) -> bool:
        op = persistence.claim_next(conn, _WORKER_NAME)
        if op is None:
            return False
        try:
            self._assess(conn, op)
        except Exception as exc:  # noqa: BLE001
            self.log.exception("fit operation %s failed", op["id"])
            persistence.fail_operation(conn, op["id"], f"unexpected worker error: {exc!r}", requeue=False)
        return True

    def _assess(self, conn, op) -> None:
        op_id = op["id"]
        snap = persistence.snapshot_get(conn, op["posting_id"])
        job_text = persistence.description_for(conn, op["posting_id"])
        if snap is None or job_text is None:
            persistence.fail_operation(
                conn, op_id,
                "This posting is not in the fit index. Run a fresh search and pick a "
                "posting from the results, or rebuild the index.",
                requeue=False,
            )
            return

        resume_text = op["resume_text"]
        if op["resume_addendum"]:
            resume_text = resume_text + "\n\n" + op["resume_addendum"]
        assessor = op["assessor"] or "rule"
        posting_hash = snap["content_hash"]

        # Engine v2 (2026-09-23): the same engine the Jobs page chips, the job
        # drawer and tailoring use, so this tab is the detailed view of one
        # chip rather than a second opinion. Rows written by v1 keep their
        # payload and still render (service.operation_view).
        key = persistence.cache_key(
            op["resume_version"], posting_hash, "engine_v2",
            engine_v2.ENGINE_VERSION, engine_v2.CANONICAL_SCHEMA_VERSION, evidence.EVIDENCE_INDEX_VERSION,
        )
        cached = persistence.cache_get(conn, key)
        if cached is not None:
            persistence.complete_operation(conn, op_id, cached["verdict"], cached["rationale"], cached["result"])
            return

        try:
            state = engine_v2.assess(resume_text, job_text, snap["title"] or "")
            fit = engine_v2.to_canonical(state, resume_version=op["resume_version"], job_hash=posting_hash,
                                         posting_id=op["posting_id"])
        except Exception as exc:  # noqa: BLE001 - a technical failure, never a verdict
            persistence.fail_operation(conn, op_id, f"assessment failed: {exc}", requeue=False)
            return

        # Every quoted piece of evidence comes from the candidate's own index, so
        # it must be text that is really in the resume: cheap, and it keeps the
        # v1 promise that nothing is quoted at the person that they did not write.
        haystack = normalize_ws(resume_text).lower()
        unquoted = [e for r in fit["requirements"] for e in (r.get("evidence") or [])
                    if normalize_ws(e).lower() not in haystack]
        if unquoted:
            persistence.fail_operation(
                conn, op_id, "assessment failed validation: evidence not found in the resume: " + unquoted[0][:120],
                requeue=False)
            return

        questions.annotate(fit)
        verdict, rationale = fit["final"]["verdict"], fit["final"]["reason"]
        result = {
            **fit,
            "clarification_questions": fit["clarifications"],
            "index_version": state["index"]["index_version"],
            "posting_content_hash": posting_hash,
            "posting_title": snap["title"],
            "posting_company": snap["company_name"],
            "apply_url": snap["apply_url"] or snap["canonical_url"],
        }
        persistence.cache_put(conn, key, verdict, rationale, result)
        persistence.complete_operation(conn, op_id, verdict, rationale, result)

    # -- index upkeep ---------------------------------------------
    # No wall-clock timer and no startup build. The index is refreshed only
    # when a Job Portal sync has completed since the last build (checked on an
    # idle throttle), or on the admin "Rebuild" button, or via the CLI.
    #
    # The refresh (a full scan of open postings, ~20-30s) runs on its OWN
    # short-lived thread with its OWN connection, so it never blocks the
    # assessment drain loop. WAL + busy_timeout serialises the two writers
    # (snapshot/fts vs. fit_operations) at the page level, not for the whole
    # refresh.

    def _refresh_index(self, _conn=None) -> None:
        if self.index_refreshing:
            return
        self.index_refreshing = True
        threading.Thread(target=self._do_refresh_index, name="fit-index-refresh", daemon=True).start()

    def _do_refresh_index(self) -> None:
        conn = db.connect(self._db_path)
        try:
            self.last_index_stats = index.refresh(conn, conn, log=self.log)
            self.last_index_refresh = time.time()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"index refresh failed: {exc!r}"
            self.log.exception("fit index refresh failed")
        finally:
            conn.close()
            self.index_refreshing = False


def _log_path(db_path):
    # Same logs/ directory the rest of the app writes to.
    from pathlib import Path
    return Path(db_path).resolve().parent.parent / "logs" / "job_portal.log"


def ensure_started(db_path) -> FitWorker:
    """Idempotent. First call spins the thread up; later calls return it."""
    global _worker
    with _lock:
        if _worker is None:
            _worker = FitWorker(db_path)
            _worker.start()
        return _worker


def current() -> "FitWorker | None":
    return _worker
