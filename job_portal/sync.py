"""Sweep active boards, upsert their postings, close the ones that vanished.

Each board is swept inside its own transaction: a board that errors partway
rolls back cleanly and is recorded as a failure, without touching any other
board's data or falsely closing its own postings.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .connectors import CONNECTORS
from .connectors.base import StillListed
from .db import connect as db_connect, transaction
from .http import CircuitOpen, HttpClient, NotFound
from .util import iso_age_days
from .store import (
    retire_case_duplicates,
    touch_seen,
    close_missing,
    finish_run,
    iter_boards,
    record_board_failure_kind,
    record_sweep_health,
    record_sweep_result,
    start_run,
    upsert_posting,
)


# ATSs where every customer has its own host ({tenant}.myworkdayjobs.com,
# {tenant}.icims.com). The per host rate limit applies to each tenant separately,
# so their boards can be split across threads without any host seeing more than
# one request a second. Every other ATS is one shared API host and stays on one
# thread, exactly as polite as the sequential sweep was.
_TENANT_HOST_ATS = {"workday", "icims"}

# Times one worker waits out an open circuit breaker per sweep (sweep_patiently).
MAX_CIRCUIT_WAITS = 3


# Share of boards that may fail for their own reasons (an employer's site answering 403 or 500, a malformed
# response) before a run counts as failed. At about 21,600 boards some always do: every daily run from 2026-10-14
# to 2026-10-25 was ok = 0 for 7 to 33 broken boards while 99.9% synced, so the flag stopped meaning anything.
# The day 188 boards failed (2026-10-17, 0.96%) still counts as a failure. Every error stays in the run's notes.
BROKEN_BOARD_SHARE = 0.005


def run_ok(stats: dict, broken: int) -> bool:
    total = stats.get("boards_total") or 0
    return stats.get("boards_ok", 0) > 0 and broken <= BROKEN_BOARD_SHARE * total


def _tenant_host(board: dict) -> str:
    # workday tokens are "{tenant}.{datacenter}:{site}"; one tenant's sites share a host.
    return board["token"].split(":", 1)[0] if board["ats"] == "workday" else board["token"]


def _groups(boards: list[dict], shards: int) -> list[list[dict]]:
    """Boards that may be swept at the same time, one list per worker. Order
    within a group is the original order."""
    out: dict[str, list[dict]] = {}
    for b in boards:
        if b["ats"] in _TENANT_HOST_ATS and shards > 1:
            n = int(hashlib.sha256(_tenant_host(b).encode()).hexdigest()[:8], 16) % shards
            key = f"{b['ats']}#{n}"
        else:
            key = b["ats"]
        out.setdefault(key, []).append(b)
    return list(out.values())


def run_sync(
    cfg: Config,
    conn: sqlite3.Connection,
    log: logging.Logger,
    *,
    ats: str | None = None,
    only_token: str | None = None,
    on_board=None,
) -> dict:
    max_age = cfg.max_posting_age_days
    params = {"ats": ats, "only_token": only_token, "max_posting_age_days": max_age}
    run_id = start_run(conn, "sync", params)
    retired = retire_case_duplicates(conn)
    if retired:
        log.info("retired %d Workday board(s) that were another spelling of a kept board", retired)

    boards = [dict(b) for b in iter_boards(conn, ats=ats)]
    if only_token:
        boards = [b for b in boards if b["token"] == only_token]

    stats = {
        "boards_total": len(boards),
        "boards_ok": 0,
        "boards_failed": 0,
        "postings_seen": 0,
        "postings_new": 0,
        "postings_changed": 0,
        "postings_reopened": 0,
        "postings_closed": 0,
        "postings_skipped_old": 0,
    }
    errors: list[dict] = []
    skipped_empty: list[str] = []
    suspect_partial: list[str] = []
    confirmed_gone: list[str] = []

    lock = threading.Lock()
    done = [0]

    def add(key: str, n: int) -> None:
        with lock:
            stats[key] += n

    def sweep(board: dict, conn: sqlite3.Connection, http: HttpClient, retry: bool = False) -> str | None:
        """One board, start to finish. Runs on a worker thread with that thread's
        own connection and HTTP client (see _groups)."""
        if on_board is not None:
            # Lets a caller (the dashboard's refresh button) show progress
            # without waiting for the whole sweep to finish.
            with lock:
                done[0] += 1
                n = done[0]
            on_board(n, len(boards), f"{board['ats']}:{board['token']}")
        connector = CONNECTORS.get(board["ats"])
        if connector is None:
            errors.append({"board": board["token"], "error": f"no connector for {board['ats']}"})
            add("boards_failed", 1)
            return

        label = f"{board['ats']}:{board['token']}"
        try:
            seen: list[str] = []
            per = {"new": 0, "changed": 0, "reopened": 0, "unchanged": 0}
            skipped = 0
            # skip_detail runs inside the connector, so an age rejection
            # there never reaches the loop below. Without this counter those
            # postings would be reported as "unchanged" and the run would
            # claim 0 skipped-as-old while silently dropping thousands.
            age_skipped = [0]

            def skip_detail(external_id: str, fingerprint: str, posted_at=None) -> bool:
                """Would fetching this posting's full record be wasted?

                Two ways it would be. It is already stored unchanged (same
                list-level fingerprint), or it is past the age cap and would
                be dropped the moment it arrived - no point paying a request
                per posting to download something we are about to discard.
                """
                age = iso_age_days(posted_at)
                if max_age and age is not None and age > max_age:
                    age_skipped[0] += 1
                    return True
                return conn.execute(
                    "SELECT 1 FROM postings WHERE source_ats = ? AND board_token = ?"
                    " AND external_id = ? AND status = 'open'"
                    " AND description_text IS NOT NULL AND updated_at = ?",
                    (board["ats"], board["token"], external_id, fingerprint),
                ).fetchone() is not None

            # Drain the connector BEFORE opening the write transaction.
            # SmartRecruiters issues one HTTP request per posting, so
            # iterating inside the transaction would hold a write lock for
            # minutes - and the HTTP client, which has its own connection
            # for the conditional-request cache, would block behind it until
            # busy_timeout expired and the whole board failed with
            # "database is locked". Fetching first costs a board's worth of
            # postings in memory (tens of MB at worst) and keeps the write
            # window to what it always was: a burst of local upserts.
            fetched: list = []
            for item in connector.list_postings(http, board["token"], skip_detail):
                if isinstance(item, StillListed):
                    # Present but not fetched - already stored unchanged,
                    # too old to keep, or over this run's detail budget.
                    # Counted as seen so close_missing cannot bury it.
                    seen.append(item.external_id)
                    per["unchanged"] += 1
                    continue
                # A board still listing a role first published years ago is
                # showing an evergreen or forgotten req. Skip it, but count
                # it as seen so close_missing does not record a closure that
                # never happened - it simply stops being refreshed and ages
                # out through the retention window.
                age = iso_age_days(item.posted_at)
                if max_age and age is not None and age > max_age:
                    seen.append(item.external_id)
                    skipped += 1
                    continue
                seen.append(item.external_id)
                fetched.append(item)

            with transaction(conn):
                for posting in fetched:
                    per[upsert_posting(conn, posting)] += 1

                touch_seen(conn, board["ats"], board["token"], seen)
                # Distinct ids: a listing that repeats a page (Workday past its
                # end) must not inflate the board's trusted count (2026-09-30).
                seen_count = len(set(seen))
                prev_trusted = board["job_count"] or 0
                prev_observed = board["last_observed_count"]
                was_suspect = board["sweep_status"] == "suspect_partial"

                # An HTTP 200 carrying an empty job list is indistinguishable
                # from a board that genuinely emptied overnight - but for a
                # board that had postings yesterday it is far more often an
                # ATS glitch, and acting on it would close every job at once.
                # Require two consecutive empty sweeps: this run records
                # job_count = 0, so if the next one is empty too the guard
                # no longer applies and the closures go through.
                suspicious_empty = not seen and prev_trusted > 0

                # The harder case: a sweep that DID return postings but far
                # fewer than this board's trusted count. An ATS pagination
                # change, a mid-walk timeout a connector swallowed, or a
                # parser regression can hand back 20 postings for a
                # 700-posting board - and close_missing would then bury the
                # other 680. Hold the closures and flag the board instead.
                # A board bigger than the connector walks (Workday and iCIMS stop at
                # 2,000 postings, SmartRecruiters at 4,000) always "falls short" of
                # its trusted count. That is the cap, not a broken sweep: hold its
                # closures (postings past the cap were simply not looked at) without
                # flagging the board, every day, as suspect (2026-09-27).
                # The connector says so itself (listing_capped): counting against the
                # cap missed Lowe's at 1,999 of a 2,000 walk (one listing had no
                # usable id), so it read as a short sweep again (2026-09-29).
                cap = getattr(connector, "listing_cap", None)
                is_capped = getattr(connector, "listing_capped", None)
                capped = bool(is_capped(board["token"])) if callable(is_capped) else bool(cap) and seen_count >= cap
                # Only against a count a previous sweep saw. A board never swept
                # has nothing stored to close, and its only baseline is the
                # ATS's estimate, so a "short" first sweep is noise, not a
                # broken walk (2026-09-30).
                swept_before = prev_observed is not None
                partial_drop = (
                    not capped
                    and swept_before
                    and cfg.sweep_partial_drop_fraction > 0
                    and seen_count > 0
                    and prev_trusted >= cfg.sweep_partial_min_prev
                    and seen_count < prev_trusted * cfg.sweep_partial_drop_fraction
                )
                # If the board was ALREADY suspect and this second, separate
                # sweep lands at roughly the same low count, the drop is real
                # - a transient glitch would not reproduce the same number -
                # so let the closures through. Same escape hatch the empty
                # guard gets from having recorded job_count = 0.
                if (
                    partial_drop and was_suspect and prev_observed is not None
                    and seen_count >= prev_observed * cfg.sweep_partial_drop_fraction
                ):
                    partial_drop = False

                if capped:
                    closed = 0
                    log.info("%s  listing capped at %d of about %d; closures held, not flagged",
                             label, cap, prev_trusted)
                    record_sweep_result(conn, board["id"], True, None, cfg.deactivate_after)
                    record_sweep_health(conn, board["id"], None, None, seen_count)
                elif suspicious_empty:
                    closed = 0
                    skipped_empty.append(label)
                    log.warning(
                        "%s  returned 0 postings but had %d - not closing them this run",
                        label, prev_trusted,
                    )
                    record_sweep_result(conn, board["id"], True, 0, cfg.deactivate_after)
                    record_sweep_health(conn, board["id"], None, None, 0)
                elif partial_drop:
                    closed = 0
                    reason = (
                        f"sweep saw {seen_count} postings, under "
                        f"{cfg.sweep_partial_drop_fraction:g} x trusted {prev_trusted}; "
                        f"closures held for this board"
                    )
                    suspect_partial.append(label)
                    log.warning("%s  %s", label, reason)
                    # Pass None so the trusted job_count is preserved: the
                    # next sweep must compare against the real baseline, not
                    # this run's short number.
                    record_sweep_result(conn, board["id"], True, None, cfg.deactivate_after)
                    record_sweep_health(conn, board["id"], "suspect_partial", reason, seen_count)
                else:
                    closed = close_missing(conn, board["ats"], board["token"], seen)
                    record_sweep_result(conn, board["id"], True, seen_count, cfg.deactivate_after)
                    record_sweep_health(conn, board["id"], None, None, seen_count)

            add("boards_ok", 1)
            add("postings_seen", len(seen))
            skipped += age_skipped[0]
            add("postings_skipped_old", skipped)
            add("postings_new", per["new"])
            add("postings_changed", per["changed"])
            add("postings_reopened", per["reopened"])
            add("postings_closed", closed)
            log.info(
                "%s  seen=%d new=%d changed=%d reopened=%d closed=%d old=%d",
                label, len(seen), per["new"], per["changed"], per["reopened"], closed, skipped,
            )
        except CircuitOpen as exc:
            if retry:
                return "circuit"      # the caller waits out the cooldown and tries once more
            add("boards_failed", 1)
            errors.append({"board": label, "error": str(exc)})
            log.warning("%s  skipped: %s", label, exc)
        except NotFound as exc:
            # The board's OWN endpoint answered 404 - not a single posting
            # 404 (connectors already handle that internally as a normal
            # removal-between-list-and-detail case) but the whole board.
            # Far more likely the company removed or renamed its careers
            # page than a transient blip - discovery already trusts a
            # single 404 to drop a brand-new candidate token for exactly
            # this reason. For a board already in the store, still
            # require it TWICE running before treating it as confirmed:
            # this fetch is the first thing list_postings does, so "twice"
            # means two separate sweeps, not two requests in one - a
            # multi-hour ATS-side outage that happens to return 404
            # instead of 5xx can't nuke a board's postings from one
            # unlucky day. Once confirmed, close its postings immediately
            # instead of leaving them open with dead apply links until the
            # retention purge catches them, up to a week later.
            add("boards_failed", 1)
            errors.append({"board": label, "error": repr(exc)})
            confirmed = board.get("last_failure_kind") == "not_found"
            gone_closed = 0
            with transaction(conn):
                record_sweep_result(conn, board["id"], False, None, cfg.deactivate_after)
                record_board_failure_kind(conn, board["id"], "not_found")
                if confirmed:
                    gone_closed = close_missing(conn, board["ats"], board["token"], [])
                    # Retire it now. It used to stay active until eight failed
                    # sweeps, failing every run in between (2026-09-30).
                    # Discovery re-verifies inactive boards, so one that comes
                    # back is reactivated by upsert_board.
                    conn.execute("UPDATE boards SET active = 0, sweep_status = NULL, sweep_status_reason = NULL"
                                 " WHERE id = ?", (board["id"],))
            if confirmed:
                add("postings_closed", gone_closed)
                if gone_closed:
                    confirmed_gone.append(label)
                log.warning(
                    "%s  404 twice running - board confirmed gone, closed %d posting(s)",
                    label, gone_closed,
                )
            else:
                log.warning("%s  404 (first strike, not yet closing its postings): %s", label, exc)
        except Exception as exc:  # noqa: BLE001 - one board must not sink the run
            add("boards_failed", 1)
            errors.append({"board": label, "error": repr(exc)})
            with transaction(conn):
                record_sweep_result(conn, board["id"], False, None, cfg.deactivate_after)
                record_board_failure_kind(conn, board["id"], "other")
            log.warning("%s  failed: %r", label, exc)


    def sweep_patiently(board: dict, conn: sqlite3.Connection, http: HttpClient, waits: list) -> None:
        """sweep(), but when the host's circuit breaker is open, wait for it to
        close and try this board once more, instead of failing it and every
        board after it on that host in the same second: on 2026-09-28 one
        SmartRecruiters hiccup at 11:07 skipped all 76 boards from "s" to "z".
        At most MAX_CIRCUIT_WAITS waits per worker, so a host that is really down
        cannot stall a sweep for hours."""
        if sweep(board, conn, http, retry=waits[0] > 0) != "circuit":
            return
        waits[0] -= 1
        pause = http.cooldown_left() + 1
        log.warning("%s:%s  host circuit open; waiting %.0fs, then one more try", board["ats"], board["token"], pause)
        time.sleep(pause)
        sweep(board, conn, http, retry=False)

    groups = _groups(boards, cfg.sync_tenant_shards)
    workers = max(1, min(cfg.sync_workers, len(groups)))
    if workers == 1:
        waits = [MAX_CIRCUIT_WAITS]
        with HttpClient(cfg) as http:
            for group in groups:
                for board in group:
                    sweep_patiently(board, conn, http, waits)
    else:
        def run_group(group: list[dict]) -> None:
            own = db_connect(cfg.db_path)
            waits = [MAX_CIRCUIT_WAITS]
            try:
                with HttpClient(cfg) as http:
                    for board in group:
                        sweep_patiently(board, own, http, waits)
            finally:
                own.close()

        # Largest groups first so the longest one starts at once.
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="sync") as pool:
            for future in [pool.submit(run_group, g) for g in sorted(groups, key=len, reverse=True)]:
                future.result()

    stats["boards_empty_guarded"] = len(skipped_empty)
    if skipped_empty:
        errors.append({"empty_boards_not_closed": skipped_empty[:50]})
    stats["boards_suspect_partial"] = len(suspect_partial)
    if suspect_partial:
        errors.append({"suspect_partial_boards": suspect_partial[:50]})
        log.warning(
            "%d board(s) returned a suspiciously short list; closures held: %s",
            len(suspect_partial), ", ".join(suspect_partial[:20]),
        )
    stats["boards_confirmed_gone"] = len(confirmed_gone)
    if confirmed_gone:
        errors.append({"boards_confirmed_gone": confirmed_gone[:50]})
    # A board answering 404 is a company that removed its careers page, which
    # happens every day at this size. It is handled above (postings closed,
    # board retired), so it does not make the run a failure. Anything else
    # does. Before 2026-09-30 any 404 made every run ok = 0, and the health
    # checks had to learn to ignore the flag instead.
    broken = [e for e in errors if "board" in e and "NotFound(" not in str(e.get("error", ""))]
    ok = run_ok(stats, len(broken))
    finish_run(conn, run_id, ok, stats, errors)
    return stats
