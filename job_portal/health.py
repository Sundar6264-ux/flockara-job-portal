"""Service health: is the data pipeline actually fresh, or has it quietly
stopped?

`GET /health` and `job_portal health` both call `assess()`. It returns one
`status` - `healthy` | `degraded` | `critical` - which is the worst of a set
of independent checks, plus the per-check detail so an operator (or an alert
script) can see *which* thing is wrong.

`degraded` means "the service still answers, but the pipeline or its safety
nets need attention" (a sync missed its window, boards are failing, closures
are held). `critical` means "treat this as down" (no successful sync in over
two days, a run wedged for a day, a quarter of the store gone, disk almost
full) - `/health` returns HTTP 503 for it so an uptime monitor notices.

Thresholds are module constants, tied to the cron cadence in docs/DEVELOPMENT.md
("Scheduling"): sync daily at 06:17, backup every 2 days at 04:00. If that
schedule changes, change these with it.
"""

from __future__ import annotations

import json
import os

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Config
from .util import iso_age_hours, utcnow

HEALTHY, DEGRADED, CRITICAL = "healthy", "degraded", "critical"
_RANK = {HEALTHY: 0, DEGRADED: 1, CRITICAL: 2}

# --- thresholds (hours unless noted) ----------------------------------------
SYNC_STALE_H = 30            # daily sync + slack: past this it missed a run
SYNC_CRITICAL_H = 54        # missed two daily syncs
SYNC_FULL_SWEEP_MIN_BOARDS = 100    # excludes a single-board debug/retry run
                                     # (e.g. `sync --board X`) from counting as
                                     # "the pipeline swept recently" - a full
                                     # sweep touches thousands of boards
RUN_STUCK_DEGRADED_H = 6    # a full sync legitimately runs ~2.5h at current board count
RUN_STUCK_CRITICAL_H = 24   # a run "in progress" this long crashed without marking itself done
ORPHAN_RECENT_H = 48       # a superseded unfinished row older than this is just cruft, not a live concern
BOARDS_FAILING_DEGRADED = 20        # active boards with consecutive_failures > 0
BOARDS_SUSPECT_DEGRADED = 5         # boards holding closures (see sync.py partial-sweep guard)
OPEN_DROP_DEGRADED = 0.15   # fraction of the rolling baseline lost
OPEN_DROP_CRITICAL = 0.30
BASELINE_MAX_AGE_H = 8 * 24         # oldest run within this window is the baseline
DISK_FREE_DEGRADED_GB = 5.0
DISK_FREE_CRITICAL_GB = 2.0
BACKUP_STALE_DEGRADED_H = 60        # backup runs every 2 days; past 2.5 it slipped
BACKUP_STALE_MAX_H = 7 * 24         # still only degraded - a stale backup is a risk, not an outage
# Since 2026-10-26 the box-wide backup (flockara-infra/backup/full_backup.sh) is Job Portal's backup: a nightly
# "daily" archive carries its own tables (accounts, job statuses, boards, runs), Sunday's "full" archive the whole
# database, and both are copied to iCloud. scripts/backup.sh's own every-other-night copy was retired.
FULL_BACKUP_DIR = Path(os.environ.get("FULL_BACKUP_DIR", "/home/sundar/full-backups"))
FULL_DAILY_STALE_H = 30             # one runs every night at 02:30
FULL_WEEKLY_STALE_H = 8 * 24 + 6    # Sunday's, so up to a week old plus slack
OFFSITE_STALE_DEGRADED_H = 72       # offsite piggybacks the same cron; a bit more slack for a flaky upload
FIT_OP_STUCK_H = 1                  # a queued assessment older than this is wedged


def _worst(*statuses: str) -> str:
    return max(statuses, key=lambda s: _RANK.get(s, 0))


def _check_sync(conn: sqlite3.Connection) -> dict:
    """Is a full sync sweep happening on schedule - not "did every single
    board succeed". Real bug (found 2026-09-16, live): this used to require
    `ok = 1` (zero board failures anywhere in the whole sweep), so a
    handful of permanently dead boards (a company renamed or removed its
    careers page - completely normal, ongoing background churn the
    `confirmed_gone` mechanic already closes out gracefully) kept this
    CRITICAL for 6 straight days even though a full sweep completed daily
    and ingested thousands of new postings each time: real numbers from
    that week were 4-7 failed boards out of ~3,340 (0.1-0.2%). Board-level
    failure counts already have their own appropriately-thresholded signal
    in `_check_boards` below (`BOARDS_FAILING_DEGRADED`, capped at
    DEGRADED), and the most recent run's own `ok` flag is separately
    surfaced by `_check_last_run` (also capped at DEGRADED, never
    CRITICAL) - this check's only job is "did a real sweep complete
    recently", so it now looks at `finished_at` regardless of `ok`.
    `boards_total >= SYNC_FULL_SWEEP_MIN_BOARDS` still excludes a targeted
    single-board debug run (`sync --board X`) from counting as evidence
    the whole pipeline is fresh."""
    row = conn.execute(
        "SELECT id, finished_at FROM runs WHERE kind = 'sync'"
        " AND finished_at IS NOT NULL AND boards_total >= ?"
        " ORDER BY id DESC LIMIT 1",
        (SYNC_FULL_SWEEP_MIN_BOARDS,),
    ).fetchone()
    if row is None:
        return {"status": CRITICAL, "detail": "no full sync sweep on record",
                "last_ok_at": None, "age_hours": None}
    age = iso_age_hours(row["finished_at"])
    if age is None:
        status = DEGRADED
    elif age >= SYNC_CRITICAL_H:
        status = CRITICAL
    elif age >= SYNC_STALE_H:
        status = DEGRADED
    else:
        status = HEALTHY
    return {"status": status, "last_ok_at": row["finished_at"], "age_hours": age,
            "detail": f"last sync sweep {age}h ago" if age is not None else "unparseable timestamp"}


def _check_running(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT id, kind, started_at FROM runs WHERE finished_at IS NULL"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return {"status": HEALTHY, "detail": "no run in progress",
                "run_id": None, "kind": None, "started_at": None, "age_hours": None}
    age = iso_age_hours(row["started_at"])
    superseded = conn.execute(
        "SELECT COUNT(*) c FROM runs WHERE finished_at IS NOT NULL AND id > ?", (row["id"],)
    ).fetchone()["c"]
    if superseded:
        # A later run has finished since, so this row is not the pipeline being
        # stuck now - it is an orphan left by a past crash. A recent one is
        # worth a nudge (a run crashed in the last day or two); an old one is
        # just a stale row to delete when convenient and should not hold the
        # whole endpoint yellow. Either way: DELETE FROM runs WHERE id = <id>.
        recent = age is not None and age < ORPHAN_RECENT_H
        return {"status": DEGRADED if recent else HEALTHY,
                "run_id": row["id"], "kind": row["kind"],
                "started_at": row["started_at"], "age_hours": age, "orphan": True,
                "detail": f"orphaned run row #{row['id']} ({row['kind']}, {age}h old, "
                          f"never marked finished); a newer run has completed since"
                          + ("" if recent else " - stale, safe to delete")}
    if age is None or age >= RUN_STUCK_CRITICAL_H:
        status = CRITICAL
    elif age >= RUN_STUCK_DEGRADED_H:
        status = DEGRADED
    else:
        status = HEALTHY
    detail = (
        f"{row['kind']} run #{row['id']} in progress {age}h"
        if status == HEALTHY
        else f"{row['kind']} run #{row['id']} has been 'in progress' for {age}h - likely crashed"
    )
    return {"status": status, "run_id": row["id"], "kind": row["kind"],
            "started_at": row["started_at"], "age_hours": age, "detail": detail}


def _check_last_run(conn: sqlite3.Connection) -> dict:
    """The newest finished run. A sync whose only failures are boards answering
    404 (a company removed or renamed its careers page: normal daily churn, and
    handled by the boards check and by closing their postings) is healthy; any
    other failure is not. Before 2026-09-26 any failed board made this DEGRADED
    every single day, the same too strict rule already fixed in _check_sync and
    the fit index trigger, so the warning had stopped meaning anything."""
    row = conn.execute(
        "SELECT id, kind, ok, notes FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return {"status": HEALTHY, "detail": "no finished run yet", "run_id": None}
    if row["ok"]:
        return {"status": HEALTHY, "run_id": row["id"], "kind": row["kind"],
                "detail": f"last run (#{row['id']} {row['kind']}) finished clean"}
    gone, other = _board_errors(row["notes"])
    if row["kind"] == "sync" and gone and not other:
        return {"status": HEALTHY, "run_id": row["id"], "kind": row["kind"], "boards_gone": gone,
                "detail": f"last run (#{row['id']} sync) finished; {gone} board(s) no longer exist (404)"}
    return {"status": DEGRADED, "run_id": row["id"], "kind": row["kind"],
            "detail": f"last run (#{row['id']} {row['kind']}) reported failures - see its notes"}


def _board_errors(notes: str | None) -> tuple[int, int]:
    """(boards that answered 404, every other board error) from a run's notes."""
    try:
        errors = (json.loads(notes or "{}") or {}).get("errors") or []
    except (ValueError, AttributeError):
        return 0, 1
    gone = other = 0
    for e in errors:
        if isinstance(e, dict) and "board" in e:
            if "NotFound(" in str(e.get("error", "")):
                gone += 1
            else:
                other += 1
    return gone, other


def _check_boards(conn: sqlite3.Connection) -> dict:
    failing = conn.execute(
        "SELECT COUNT(*) c FROM boards WHERE active = 1 AND consecutive_failures > 0"
    ).fetchone()["c"]
    suspect = conn.execute(
        "SELECT COUNT(*) c FROM boards WHERE active = 1 AND sweep_status = 'suspect_partial'"
    ).fetchone()["c"]
    # Informational only - already counted in `failing` above (a confirmed-gone
    # board is still failing every sweep), surfaced separately so "why" is
    # visible without reading the run notes: these are boards whose postings
    # were already closed because the board 404'd twice running, not ones
    # still silently holding stale open postings.
    gone = conn.execute(
        "SELECT COUNT(*) c FROM boards WHERE last_failure_kind = 'not_found'"
    ).fetchone()["c"]
    status = HEALTHY
    if failing >= BOARDS_FAILING_DEGRADED or suspect >= BOARDS_SUSPECT_DEGRADED:
        status = DEGRADED
    return {"status": status, "failing": failing, "suspect_partial": suspect,
            "confirmed_gone": gone,
            "detail": f"{failing} board(s) failing, {suspect} holding closures, "
                      f"{gone} confirmed gone (postings closed)"}


def _check_open_postings(conn: sqlite3.Connection) -> dict:
    current = conn.execute(
        "SELECT COUNT(*) c FROM postings WHERE status = 'open'"
    ).fetchone()["c"]
    baseline_row = conn.execute(
        "SELECT postings_open, finished_at FROM runs"
        " WHERE postings_open IS NOT NULL AND finished_at >= ?"
        " ORDER BY id ASC LIMIT 1",
        (_hours_ago(BASELINE_MAX_AGE_H),),
    ).fetchone()
    if baseline_row is None or not baseline_row["postings_open"]:
        return {"status": HEALTHY, "open_postings": current, "baseline": None,
                "drop_fraction": None, "detail": "no baseline yet (needs a few days of runs)"}
    baseline = baseline_row["postings_open"]
    drop = (baseline - current) / baseline
    if drop >= OPEN_DROP_CRITICAL:
        status = CRITICAL
    elif drop >= OPEN_DROP_DEGRADED:
        status = DEGRADED
    else:
        status = HEALTHY
    return {"status": status, "open_postings": current, "baseline": baseline,
            "baseline_at": baseline_row["finished_at"], "drop_fraction": round(drop, 3),
            "detail": f"{current} open vs baseline {baseline} ({-drop:+.1%})"}   # a rise shows as +


def _check_disk(db_path: Path) -> dict:
    try:
        usage = shutil.disk_usage(db_path.parent)
    except OSError as exc:
        return {"status": DEGRADED, "detail": f"could not stat disk: {exc}"}
    free_gb = usage.free / 1e9
    try:
        db_gb = db_path.stat().st_size / 1e9
    except OSError:
        db_gb = None
    if free_gb < DISK_FREE_CRITICAL_GB:
        status = CRITICAL
    elif free_gb < DISK_FREE_DEGRADED_GB:
        status = DEGRADED
    else:
        status = HEALTHY
    return {"status": status, "free_gb": round(free_gb, 1),
            "db_gb": round(db_gb, 2) if db_gb is not None else None,
            "detail": f"{free_gb:.1f} GB free"
                      + (f", db {db_gb:.1f} GB" if db_gb is not None else "")}


def _check_backup(cfg: Config) -> dict:
    # scripts/backup.sh writes rotating copies here; the cron target is
    # <repo>/backups (see docs/DEVELOPMENT.md "Scheduling"). Overridable for tests via
    # JOBPORTAL_BACKUP_DIR, otherwise the repo-root default the cron uses.
    backup_dir = cfg.backup_dir
    if not backup_dir.is_dir():
        return {"status": DEGRADED, "detail": f"no backup directory at {backup_dir}",
                "newest_age_hours": None}
    archives = [p for p in backup_dir.iterdir()
                if p.name.startswith("job_portal-") and p.name.endswith(".db.gz")]
    if not archives:
        return _check_box_backup()
    newest = max(archives, key=lambda p: p.stat().st_mtime)
    age_h = round(
        (datetime.now(timezone.utc).timestamp() - newest.stat().st_mtime) / 3600, 1
    )
    status = DEGRADED if age_h >= BACKUP_STALE_DEGRADED_H else HEALTHY
    return {"status": status, "newest": newest.name, "newest_age_hours": age_h,
            "detail": f"newest local backup {newest.name} is {age_h}h old"}


def _check_box_backup(directory: Path | None = None) -> dict:
    """Job Portal's own copy is retired: the box-wide daily (its tables) and full (the database) archives cover it."""
    directory = directory or FULL_BACKUP_DIR
    now = datetime.now(timezone.utc).timestamp()

    def newest(prefix: str):
        found = sorted(directory.glob(f"{prefix}-*.tar.zst.gpg")) if directory.is_dir() else []
        return (found[-1].name, round((now - found[-1].stat().st_mtime) / 3600, 1)) if found else (None, None)

    full_name, full_age = newest("flockara-full")
    daily_name, daily_age = newest("flockara-daily")
    ages = [a for a in (full_age, daily_age) if a is not None]
    if full_name is None or not ages:
        return {"status": DEGRADED, "newest_age_hours": None,
                "detail": f"no local Job Portal backup and no full box backup in {directory}"}
    ok = min(ages) < FULL_DAILY_STALE_H and full_age < FULL_WEEKLY_STALE_H
    return {"status": HEALTHY if ok else DEGRADED, "newest": daily_name or full_name, "newest_age_hours": min(ages),
            "detail": f"box backups: {daily_name or 'no daily yet'} ({daily_age}h, Job Portal's tables), "
                      f"{full_name} ({full_age}h, the whole database)"}


def _check_offsite_backup(cfg: Config) -> dict:
    """The 3-2-1 third copy. scripts/backup.sh writes a `.offsite_last` stamp
    into the backup dir on every successful encrypted push to the rclone
    remote."""
    stamp = cfg.backup_dir / ".offsite_last"
    if not cfg.rclone_remote:
        detail = "offsite backup not configured (set JOBPORTAL_RCLONE_REMOTE, then scripts/backup.sh --init-key)"
        if stamp.is_file():
            # Configured before, env not carrying it now - still report the age.
            age_h = iso_age_hours(stamp.read_text().strip())
            return {"status": HEALTHY, "configured": False, "last_push_age_hours": age_h,
                    "detail": f"{detail}; last push was {age_h}h ago"}
        return {"status": HEALTHY, "configured": False, "last_push_age_hours": None, "detail": detail}
    if not stamp.is_file():
        return {"status": DEGRADED, "configured": True, "last_push_age_hours": None,
                "detail": f"offsite configured ({cfg.rclone_remote}) but no successful push on record"}
    age_h = iso_age_hours(stamp.read_text().strip())
    if age_h is None:
        return {"status": DEGRADED, "configured": True, "last_push_age_hours": None,
                "detail": "offsite stamp is unreadable"}
    status = DEGRADED if age_h >= OFFSITE_STALE_DEGRADED_H else HEALTHY
    return {"status": status, "configured": True, "last_push_age_hours": age_h,
            "detail": f"last offsite push to {cfg.rclone_remote} was {age_h}h ago"}


def _check_fit_index(conn: sqlite3.Connection) -> dict:
    """Informational: index staleness never escalates (nothing schedules a
    rebuild), but a queued assessment that never ran does."""
    has_tables = conn.execute(
        "SELECT COUNT(*) c FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('fit_index_meta', 'fit_operations')"
    ).fetchone()["c"]
    if has_tables < 2:
        return {"status": HEALTHY, "detail": "fit subsystem not initialised"}
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM fit_index_meta")}
    build_age = iso_age_hours(meta.get("last_build"))
    counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM fit_operations GROUP BY status"
    )}
    # Real bug (found 2026-09-16): the in-progress status persistence.py
    # actually writes is 'assessing' (see claim_next() /
    # reset_stuck_assessing()) - 'running' is never written anywhere, so
    # this never matched the one failure mode it exists for (a worker
    # dying mid-assessment, leaving a row stuck in 'assessing'). Only a
    # stale 'queued' row was ever caught.
    stuck = conn.execute(
        "SELECT COUNT(*) c FROM fit_operations WHERE status IN ('queued', 'assessing')"
        " AND created_at < ?",
        (_hours_ago(FIT_OP_STUCK_H),),
    ).fetchone()["c"]
    status = DEGRADED if stuck else HEALTHY
    return {"status": status, "index_age_hours": build_age,
            "operations": counts, "stuck_operations": stuck,
            "detail": (f"{stuck} assessment(s) stuck in queue"
                       if stuck else f"index built {build_age}h ago" if build_age is not None
                       else "index never built")}


def _hours_ago(hours: float) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(hours=hours))
        .replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def assess(conn: sqlite3.Connection, cfg: Config) -> dict:
    from . import __version__

    checks = {
        "sync": _check_sync(conn),
        "running": _check_running(conn),
        "last_run": _check_last_run(conn),
        "boards": _check_boards(conn),
        "open_postings": _check_open_postings(conn),
        "disk": _check_disk(cfg.db_path),
        "backup": _check_backup(cfg),
        "offsite_backup": _check_offsite_backup(cfg),
        "fit_index": _check_fit_index(conn),
    }
    overall = _worst(*(c["status"] for c in checks.values()))
    return {
        "status": overall,
        "ok": overall != CRITICAL,
        "version": __version__,
        "checked_at": utcnow(),
        "open_postings": checks["open_postings"]["open_postings"],
        "checks": checks,
    }
