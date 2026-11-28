"""Command-line entry point.

    python -m job_portal initdb
    python -m job_portal discover [--ats greenhouse,lever] [--add ats:token ...] [--no-common-crawl]
    python -m job_portal sync     [--ats greenhouse] [--board TOKEN]
    python -m job_portal status
    python -m job_portal boards    [--ats greenhouse] [--all]
    python -m job_portal postings  [--ats greenhouse] [--board TOKEN] [--query TEXT] [--open] [--limit N]
    python -m job_portal purge     [--days N]
    python -m job_portal maintenance
    python -m job_portal web       [--host H] [--port P]
    python -m job_portal user      add <name> [--admin] | list | passwd <name> | delete <name>
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib

from . import __version__, accounts, config, db, health, setup_tokens
from .connectors import CONNECTORS
from .discovery import run_discovery
from .store import purge_http_cache, purge_stale
from .sync import run_sync
from .util import setup_logging, utcnow


def _parse_pairs(values: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for v in values or []:
        if ":" not in v:
            raise SystemExit(f"--add expects ats:token, got {v!r}")
        ats, token = v.split(":", 1)
        if ats not in CONNECTORS:
            raise SystemExit(f"unknown ats {ats!r}; known: {', '.join(CONNECTORS)}")
        pairs.append((ats, token.strip().lower()))
    return pairs


def _escape_like(value: str) -> str:
    """Neutralise LIKE wildcards so a literal % or _ in a search term matches
    itself instead of everything."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ats_set(value: str | None) -> set[str] | None:
    if not value:
        return None
    out = {a.strip() for a in value.split(",") if a.strip()}
    unknown = out - set(CONNECTORS)
    if unknown:
        raise SystemExit(f"unknown ats: {', '.join(sorted(unknown))}")
    return out


def cmd_initdb(args, cfg, conn, log) -> int:
    db.init_db(cfg.db_path)
    log.info("schema applied to %s", cfg.db_path)
    return 0


def cmd_discover(args, cfg, conn, log) -> int:
    stats = run_discovery(
        cfg, conn, log,
        ats_filter=_ats_set(args.ats),
        manual=_parse_pairs(args.add),
        skip_common_crawl=args.no_common_crawl,
    )
    print(json.dumps(stats, indent=2))
    return 0


def cmd_sync(args, cfg, conn, log) -> int:
    stats = run_sync(cfg, conn, log, ats=args.ats, only_token=args.board)
    print(json.dumps(stats, indent=2))
    return 0 if stats["boards_failed"] == 0 else 1


CATCHUP_AFTER_HOURS = 24.5     # the daily sync starts every 24h; half an hour of slack


def cmd_catchup(args, cfg, conn, log) -> int:
    """Run the daily chain (sync, purge, semantic-index) if the last full sync is
    more than a day old. Cron calls this hourly under `flock -n` on the pipeline
    lock, so it never runs beside another pipeline job, and it finds nothing to
    do on a normal day. It exists because a reboot or crash mid-sync used to
    lose that day's sync with no retry (2026-09-16: a reboot at 06:36)."""
    from argparse import Namespace
    from .health import SYNC_FULL_SWEEP_MIN_BOARDS
    from .util import iso_age_hours
    # An unfinished run row over 12 hours old is left over from a process that
    # died: the longest run takes about 6. Younger ones may be live, since a
    # refresh from the web page runs outside the pipeline lock. Close it honestly.
    orphans = [r for r in conn.execute("SELECT id, kind, started_at FROM runs WHERE finished_at IS NULL").fetchall()
               if (iso_age_hours(r["started_at"]) or 0) > 12]
    for r in orphans:
        conn.execute("UPDATE runs SET finished_at = ?, ok = 0 WHERE id = ?", (utcnow(), r["id"]))
        log.warning("catchup: run #%d (%s) never finished (process ended mid run); closed as failed", r["id"], r["kind"])
    conn.commit()
    row = conn.execute("SELECT started_at FROM runs WHERE kind = 'sync' AND finished_at IS NOT NULL"
                       " AND boards_total >= ? ORDER BY id DESC LIMIT 1",
                       (SYNC_FULL_SWEEP_MIN_BOARDS,)).fetchone()
    age = iso_age_hours(row["started_at"]) if row else None
    if age is not None and age < CATCHUP_AFTER_HOURS:
        log.info("catchup: last full sync started %.1fh ago; nothing to do", age)
        return 0
    log.warning("catchup: last full sync started %s; running sync, purge and semantic-index now",
                f"{age:.1f}h ago" if age is not None else "never")
    rc = cmd_sync(Namespace(ats=None, board=None), cfg, conn, log)
    cmd_purge(Namespace(days=None), cfg, conn, log)
    cmd_semantic_index(Namespace(limit=None), cfg, conn, log)
    return rc


def cmd_status(args, cfg, conn, log) -> int:
    print(f"job-portal {__version__}   db: {cfg.db_path}")
    rows = conn.execute(
        """SELECT ats,
                  SUM(active) AS active,
                  COUNT(*)    AS total,
                  SUM(job_count) AS jobs
           FROM boards GROUP BY ats ORDER BY ats"""
    ).fetchall()
    print("\nboards")
    if not rows:
        print("  (none - run `discover`)")
    for r in rows:
        print(f"  {r['ats']:<12} active {r['active'] or 0:>5} / {r['total']:<5}  ~{r['jobs'] or 0} jobs")

    p = conn.execute(
        """SELECT status, COUNT(*) n FROM postings GROUP BY status"""
    ).fetchall()
    counts = {r["status"]: r["n"] for r in p}
    print(f"\npostings   open {counts.get('open', 0)}   closed {counts.get('closed', 0)}")

    runs = conn.execute(
        """SELECT kind, started_at, finished_at, ok, boards_ok, boards_failed,
                  postings_new, postings_changed, postings_closed
           FROM runs ORDER BY id DESC LIMIT 5"""
    ).fetchall()
    print("\nrecent runs")
    for r in runs:
        state = "ok " if r["ok"] else "FAIL" if r["finished_at"] else "..."
        print(
            f"  {r['started_at']}  {r['kind']:<9} {state}  "
            f"boards +{r['boards_ok']}/-{r['boards_failed']}  "
            f"postings +{r['postings_new']} ~{r['postings_changed']} x{r['postings_closed']}"
        )

    stale = conn.execute(
        """SELECT ats, token, consecutive_failures, last_success_at
           FROM boards WHERE active = 1 AND consecutive_failures > 0
           ORDER BY consecutive_failures DESC LIMIT 10"""
    ).fetchall()
    if stale:
        print("\nboards with failures")
        for r in stale:
            print(f"  {r['ats']}:{r['token']}  fails={r['consecutive_failures']}  last ok {r['last_success_at']}")

    suspect = conn.execute(
        """SELECT ats, token, last_observed_count, job_count, sweep_status_at
           FROM boards WHERE sweep_status = 'suspect_partial'
           ORDER BY sweep_status_at DESC LIMIT 20"""
    ).fetchall()
    if suspect:
        print("\nboards holding closures (partial sweep suspected)")
        for r in suspect:
            print(
                f"  {r['ats']}:{r['token']}  saw {r['last_observed_count']} "
                f"vs trusted {r['job_count']}  since {r['sweep_status_at']}"
            )
    return 0


def cmd_boards(args, cfg, conn, log) -> int:
    sql = "SELECT ats, token, company_name, job_count, active, consecutive_failures, last_success_at FROM boards"
    clauses, params = [], []
    if not args.all:
        clauses.append("active = 1")
    if args.ats:
        clauses.append("ats = ?")
        params.append(args.ats)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ats, token"
    for r in conn.execute(sql, params):
        flag = " " if r["active"] else "x"
        print(f"{flag} {r['ats']:<11} {r['token']:<28} {('?' if r['job_count'] is None else r['job_count']):>4}  {r['company_name'] or ''}")
    return 0


def cmd_postings(args, cfg, conn, log) -> int:
    sql = "SELECT source_ats, board_token, title, company_name, locations, remote, status, canonical_url FROM postings"
    clauses, params = [], []
    if args.open:
        clauses.append("status = 'open'")
    if args.ats:
        clauses.append("source_ats = ?")
        params.append(args.ats)
    if args.board:
        clauses.append("board_token = ?")
        params.append(args.board)
    if args.query:
        needle = f"%{_escape_like(args.query)}%"
        clauses.append(
            "(title LIKE ? ESCAPE '\\' OR description_text LIKE ? ESCAPE '\\')"
        )
        params += [needle, needle]
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY last_seen_at DESC LIMIT ?"
    params.append(args.limit)
    for r in conn.execute(sql, params):
        locs = ", ".join(json.loads(r["locations"] or "[]")[:2])
        rem = "remote" if r["remote"] else ""
        print(f"[{r['status']:<6}] {r['company_name'] or r['board_token']:<22} {r['title'] or '':<44} {locs} {rem}")
    return 0


def cmd_purge(args, cfg, conn, log) -> int:
    days = args.days if args.days is not None else cfg.retention_days
    with db.transaction(conn):
        result = purge_stale(conn, days, cfg.max_posting_age_days)
        cached = purge_http_cache(conn, max(days, 1))
    result["http_cache_deleted"] = cached
    result["retention_days"] = days
    log.info(
        "purge: %d postings gone (%d unseen since %s, %d published over %dd ago), "
        "%d revisions, %d cache rows",
        result["deleted"], result["deleted_stale"], result["cutoff"],
        result["deleted_too_old"], cfg.max_posting_age_days,
        result["revisions_deleted"], cached,
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_semantic_index(args, cfg, conn, log) -> int:
    """Embed job titles that have no vector yet (semantic.py). Incremental: after
    the first build only the day's new titles, a minute or two."""
    from . import semantic
    if not semantic.available():
        log.warning("semantic-index: fastembed is not installed or JOBPORTAL_SEMANTIC=off; nothing to do")
        return 0
    result = semantic.build(conn, limit=args.limit)
    log.info("semantic-index: %s", result)
    print(json.dumps(result, indent=2))
    return 0 if "error" not in result else 1


def cmd_maintenance(args, cfg, conn, log) -> int:
    """Enforce retention, compress any legacy uncompressed rows, then VACUUM.
    Cheap to run periodically after heavy discovery/close churn."""
    with db.transaction(conn):
        purged = purge_stale(conn, cfg.retention_days, cfg.max_posting_age_days)
        purged["http_cache_deleted"] = purge_http_cache(conn, max(cfg.retention_days, 1))
    tokens_dropped = setup_tokens.purge_expired(conn)
    try:
        from . import semantic
        titles_dropped = semantic.prune(conn)
        log.info("maintenance: dropped %d similar-title vectors no open posting uses", titles_dropped)
    except sqlite3.Error:
        pass

    repacked = 0
    for r in conn.execute(
        "SELECT id, raw_json FROM postings WHERE typeof(raw_json) = 'text'"
    ).fetchall():
        packed = zlib.compress(r["raw_json"].encode("utf-8"), 6)
        conn.execute("UPDATE postings SET raw_json = ? WHERE id = ?", (packed, r["id"]))
        repacked += 1

    cache_packed = 0
    for r in conn.execute("SELECT url, body FROM http_cache").fetchall():
        body = r["body"]
        if not isinstance(body, (bytes, bytearray)):
            continue
        if body[:1] == b"\x78":   # zlib magic - already packed
            continue
        conn.execute(
            "UPDATE http_cache SET body = ? WHERE url = ?",
            (zlib.compress(bytes(body), 6), r["url"]),
        )
        cache_packed += 1
    conn.commit()
    before = cfg.db_path.stat().st_size
    after, rc = _vacuum_if_room(conn, cfg.db_path, before, log)
    log.info(
        "maintenance: purged %d stale postings + %d cache rows + %d expired tokens, "
        "repacked %d + %d, vacuum %.1f MB -> %.1f MB",
        purged["deleted"], purged["http_cache_deleted"], tokens_dropped, repacked,
        cache_packed, before / 1e6, after / 1e6,
    )
    return rc


# VACUUM builds a full temporary copy of the database and then writes the whole
# file through the WAL, so it needs about twice the database's size free on the
# disk. On 2026-10-18 it ran out of space on a 28 GB database, crashed with
# "database or disk is full", and left a 27 GB WAL behind.
VACUUM_HEADROOM = 2 * 1024 ** 3


def _vacuum_if_room(conn, db_path, size: int, log) -> tuple[int, int]:
    """VACUUM when the disk can hold it, then truncate the WAL. Returns the file
    size afterwards and the exit code: 0 when it ran or was skipped for space,
    1 when it failed."""
    import shutil

    need = 2 * size + VACUUM_HEADROOM
    free = shutil.disk_usage(db_path.parent).free
    if free < need:
        log.warning("maintenance: VACUUM skipped, %.1f GB free and it needs about %.1f GB "
                    "(twice the %.1f GB database plus headroom)", free / 1e9, need / 1e9, size / 1e9)
        return size, 0
    rc = 0
    try:
        conn.execute("VACUUM")
        conn.commit()
    except sqlite3.OperationalError as exc:
        log.error("maintenance: VACUUM failed: %s", exc)
        rc = 1
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")   # return the WAL's space either way
    except sqlite3.Error as exc:
        log.warning("maintenance: WAL truncate after VACUUM failed: %s", exc)
    return db_path.stat().st_size, rc


def cmd_web(args, cfg, conn, log) -> int:
    try:
        import uvicorn
    except ImportError:
        raise SystemExit(
            "the dashboard needs the web extras: ./venv/bin/pip install -r requirements.txt"
        )
    host = args.host or cfg.resolved_web_host
    port = args.port or cfg.web_port
    log.info("dashboard on http://%s:%d", host, port)
    if host not in ("127.0.0.1", "localhost", "::1"):
        log.info("bound to %s - reachable by anything that can route to it", host)
    if accounts.count(conn) == 0:
        log.warning(
            "no accounts exist yet, so nobody can sign in. Create one with: "
            "./manage.sh user add <name> --admin"
        )
    uvicorn.run("job_portal.web:app", host=host, port=port, reload=args.reload, log_level="info")
    return 0


def cmd_user(args, cfg, conn, log) -> int:
    action = args.action
    if action == "list":
        rows = accounts.list_all(conn)
        if not rows:
            print("No accounts yet. Create one with:  ./manage.sh user add <name> --admin")
            return 0
        print(f"{'username':<20} {'name':<24} {'admin':<6} {'last login':<21} slug")
        for a in rows:
            print(f"{a['username']:<20} {a['label']:<24} "
                  f"{'yes' if a['is_admin'] else 'no':<6} "
                  f"{(a['last_login_at'] or 'never'):<21} {a['slug']}")
        return 0

    if action == "add":
        try:
            account, password = accounts.create(
                conn, args.name, args.password,
                label=args.label, email=args.email or "", is_admin=args.admin,
            )
        except accounts.AccountError as exc:
            raise SystemExit(str(exc))
        print("\nAccount created.\n")
        print(f"  username  {account['username']}")
        print(f"  password  {password}")
        print(f"  admin     {'yes' if account['is_admin'] else 'no'}")
        print("\nThis password is shown once and is not stored anywhere in readable form.")
        print("Change it with:  ./manage.sh user passwd " + account["username"])
        return 0

    if action == "passwd":
        target = accounts.get(conn, accounts.slugify(args.name))
        if target is None:
            raise SystemExit(f"No account named {args.name!r}.")
        password = args.password or accounts.generate_password()
        try:
            accounts.set_password(conn, target["slug"], password)
        except accounts.AccountError as exc:
            raise SystemExit(str(exc))
        print(f"Password for {target['username']} is now:  {password}")
        return 0

    if action == "delete":
        try:
            accounts.delete(conn, accounts.slugify(args.name))
        except accounts.AccountError as exc:
            raise SystemExit(str(exc))
        print(f"Deleted {args.name}.")
        return 0

    raise SystemExit(f"unknown user action {action!r}")


def cmd_health(args, cfg, conn, log) -> int:
    """Print the pipeline health report. Exit 0 healthy, 1 degraded, 2 critical
    - so a cron line can `job_portal health || mail ...` once alerting exists."""
    report = health.assess(conn, cfg)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(f"status: {report['status'].upper()}   ({report['checked_at']})")
        for name, check in report["checks"].items():
            print(f"  {name:14} {check['status']:9} {check.get('detail', '')}")
    return {"healthy": 0, "degraded": 1, "critical": 2}[report["status"]]


COMMANDS = {
    "initdb": cmd_initdb,
    "discover": cmd_discover,
    "sync": cmd_sync,
    "catchup": cmd_catchup,
    "status": cmd_status,
    "health": cmd_health,
    "boards": cmd_boards,
    "postings": cmd_postings,
    "maintenance": cmd_maintenance,
    "semantic-index": cmd_semantic_index,
    "purge": cmd_purge,
    "web": cmd_web,
    "user": cmd_user,
}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="job_portal", description=__doc__)
    p.add_argument("--version", action="version", version=f"job-portal {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("initdb", help="create/upgrade the database schema")

    d = sub.add_parser("discover", help="find and verify boards")
    d.add_argument("--ats", help="comma-separated ATS filter")
    d.add_argument("--add", action="append", default=[], metavar="ats:token", help="verify a token explicitly")
    d.add_argument("--no-common-crawl", action="store_true", help="only process --add / known boards")

    s = sub.add_parser("sync", help="sweep boards and upsert postings")
    s.add_argument("--ats", help="only this ATS")
    s.add_argument("--board", help="only this board token")

    sub.add_parser("catchup", help="run the daily sync chain if the last full sync is over a day old")

    sub.add_parser("status", help="operational summary")

    h = sub.add_parser("health", help="pipeline health report (exit 1 degraded, 2 critical)")
    h.add_argument("--json", action="store_true", help="emit the full report as JSON")

    sub.add_parser("maintenance", help="enforce retention, repack rows, VACUUM")

    se = sub.add_parser("semantic-index", help="embed new job titles for similar-title search")
    se.add_argument("--limit", type=int, default=None, help="at most this many titles (testing)")

    pu = sub.add_parser("purge", help="drop postings not seen within the retention window")
    pu.add_argument("--days", type=int, default=None, help="override JOBPORTAL_RETENTION_DAYS")

    u = sub.add_parser("user", help="manage dashboard accounts")
    usub = u.add_subparsers(dest="action", required=True)
    ua = usub.add_parser("add", help="create an account")
    ua.add_argument("name", help="username")
    ua.add_argument("--password", help="omit to have one generated")
    ua.add_argument("--label", help="display name (defaults to the username)")
    ua.add_argument("--email", default="")
    ua.add_argument("--admin", action="store_true")
    usub.add_parser("list", help="list accounts")
    up = usub.add_parser("passwd", help="set a new password")
    up.add_argument("name")
    up.add_argument("--password", help="omit to have one generated")
    ud = usub.add_parser("delete", help="remove an account")
    ud.add_argument("name")

    w = sub.add_parser("web", help="run the dashboard")
    w.add_argument("--host", default=None)
    w.add_argument("--port", type=int, default=None)
    w.add_argument("--reload", action="store_true")

    b = sub.add_parser("boards", help="list boards")
    b.add_argument("--ats")
    b.add_argument("--all", action="store_true", help="include inactive")

    pp = sub.add_parser("postings", help="browse stored postings")
    pp.add_argument("--ats")
    pp.add_argument("--board")
    pp.add_argument("--query", help="substring match on title/description")
    pp.add_argument("--open", action="store_true", help="open postings only")
    pp.add_argument("--limit", type=int, default=50)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg = config.load()
    log = setup_logging(cfg.log_level, cfg.log_file)
    db.init_db(cfg.db_path)
    conn = db.connect(cfg.db_path)
    try:
        return COMMANDS[args.command](args, cfg, conn, log)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
