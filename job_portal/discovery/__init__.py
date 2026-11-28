"""Discovery run: expand the `boards` table from seed sources.

Phase 1 seed source is the Common Crawl URL index, plus any tokens passed
explicitly on the command line (`discover --add greenhouse:stripe`). Each
candidate is confirmed with the connector's verify() before it lands as an
active board. Existing boards are re-verified so a dead one accrues failures
and eventually deactivates.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from ..config import Config
from ..connectors import CONNECTORS
from ..db import transaction
from ..http import FetchError, HttpClient
from ..store import (finish_run, iter_boards, record_sweep_result, retire_case_duplicates, start_run,
                     upsert_board, workday_canonical)
from .commoncrawl import candidate_tokens


def run_discovery(
    cfg: Config,
    conn: sqlite3.Connection,
    log: logging.Logger,
    *,
    ats_filter: set[str] | None = None,
    manual: list[tuple[str, str]] | None = None,
    skip_common_crawl: bool = False,
) -> dict:
    params = {"ats_filter": sorted(ats_filter) if ats_filter else None, "manual": manual}
    run_id = start_run(conn, "discover", params)
    retire_case_duplicates(conn)

    # Start from what we already know so re-verification folds into this run.
    candidates: dict[str, set[str]] = {}
    # A board the daily sync listed successfully in the last day is proven
    # alive; verifying it again only doubles the traffic on its host. Skipping
    # those keeps discovery from growing into the 06:17 sync (2026-09-30:
    # 13,330 boards took four hours). Retired and failing boards are still
    # re-verified, which is how a board that comes back is reactivated.
    fresh_cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recently_swept = 0
    for board in iter_boards(conn, active_only=False):
        if ats_filter and board["ats"] not in ats_filter:
            continue
        if (board["active"] and not board["consecutive_failures"] and board["last_observed_count"] is not None
                and (board["last_success_at"] or "") >= fresh_cutoff):
            recently_swept += 1
            continue
        candidates.setdefault(board["ats"], set()).add(board["token"])
    known_total = sum(len(v) for v in candidates.values())

    manual_pairs = set(manual or [])
    for ats, token in manual_pairs:
        candidates.setdefault(ats, set()).add(token)

    known_ids = {
        (r["ats"], r["token"]): r["id"]
        for r in conn.execute("SELECT id, ats, token FROM boards")
    }

    stats = {"boards_total": 0, "boards_ok": 0, "boards_failed": 0, "boards_transient": 0,
             "boards_skipped_recently_swept": recently_swept}
    errors: list[dict] = []

    with HttpClient(cfg) as http:
        if not skip_common_crawl:
            harvested = candidate_tokens(
                http, log, cfg.cc_index, cfg.discovery_limit, ats_filter
            )
            for ats, tokens in harvested.items():
                candidates.setdefault(ats, set()).update(tokens)

        # Known boards are always re-verified. New candidates are capped per run
        # and taken in an order that changes every run, not alphabetically: a
        # capped alphabetical walk would keep verifying the same early letters.
        salt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        fresh = sorted(((ats, t) for ats, tokens in candidates.items() for t in tokens
                        if (ats, t) not in known_ids and (ats, t) not in manual_pairs),
                       key=lambda p: hashlib.sha256(f"{salt}:{p[0]}:{p[1]}".encode()).hexdigest())
        cap = cfg.discovery_new_per_run
        deferred = fresh[cap:] if cap and cap > 0 else []
        for ats, token in deferred:
            candidates[ats].discard(token)
        stats["boards_new_deferred"] = len(deferred)

        # One board per Workday spelling: GoToCareers and gotocareers are the
        # same site. Known spellings map to the board already kept; new ones
        # collapse to their first spelling (2026-09-30).
        if "workday" in candidates:
            keep = workday_canonical(conn)
            collapsed: dict[str, str] = {}
            for t in sorted(candidates["workday"]):
                collapsed.setdefault(t.lower(), keep.get(t.lower(), t))
            candidates["workday"] = set(collapsed.values())

        total = sum(len(v) for v in candidates.values())
        log.info(
            "verifying %d candidate boards (%d already known, %d new, %d new left for later runs)",
            total, known_total, total - known_total, len(deferred),
        )
        stats["boards_total"] = total

        for ats, tokens in sorted(candidates.items()):
            connector = CONNECTORS.get(ats)
            if connector is None:
                errors.append({"ats": ats, "error": "no connector"})
                continue
            for token in sorted(tokens):
                existing_id = known_ids.get((ats, token))

                # Three outcomes: verified / definitively dead / transient.
                # verify() returns None only for a real "not a board"; a
                # transient FetchError (429, 5xx, timeout, open circuit)
                # propagates and must NOT be held against a known-good board.
                try:
                    info = connector.verify(http, token)
                    dead = info is None
                    transient = False
                except FetchError as exc:
                    info, dead, transient = None, False, True
                    errors.append({"board": f"{ats}:{token}", "error": repr(exc)})

                if info is not None:
                    source = "manual" if (ats, token) in manual_pairs else (
                        "known" if existing_id is not None else "commoncrawl"
                    )
                    with transaction(conn):
                        known_ids[(ats, token)] = upsert_board(
                            conn, ats, token, info, discovered_via=source
                        )
                    stats["boards_ok"] += 1
                    log.debug("verified %s:%s (%d jobs)", ats, token, info.job_count)
                elif transient:
                    # Leave a known board's failure counter alone; skip a new
                    # candidate entirely - it gets another chance next run.
                    stats["boards_transient"] += 1
                elif dead and existing_id is not None:
                    with transaction(conn):
                        record_sweep_result(
                            conn, existing_id, False, None, cfg.deactivate_after
                        )
                    stats["boards_failed"] += 1
                else:
                    stats["boards_failed"] += 1

    finish_run(conn, run_id, stats["boards_ok"] > 0, stats, errors)
    log.info(
        "discovery done: %d verified, %d dead, %d transient",
        stats["boards_ok"], stats["boards_failed"], stats["boards_transient"],
    )
    return stats
