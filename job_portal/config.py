"""Configuration: every setting comes from the environment (loaded from .env),
every path resolves relative to the repo root unless absolute. Nothing about
the host machine is baked in, so the project moves servers by copying three
things - the repo, the DB file and .env - and nothing else.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _path(value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else ROOT / p


def _int(name: str, default: int) -> int:
    """A blank or malformed value falls back to the default rather than
    crashing the process - `FOO=` in a .env is a very easy mistake to make and
    should not take down a cron job."""
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _str(name: str, default: str) -> str:
    raw = (os.getenv(name) or "").strip()
    return raw or default


@dataclass(frozen=True)
class Config:
    db_path: Path
    contact: str
    host_min_interval: float
    http_timeout: float
    http_retries: int
    circuit_threshold: int
    circuit_cooldown: float
    cc_index: str
    discovery_limit: int
    discovery_new_per_run: int
    deactivate_after: int
    sweep_partial_drop_fraction: float
    sync_workers: int
    sync_tenant_shards: int
    sweep_partial_min_prev: int
    retention_days: int
    max_posting_age_days: int
    backup_dir: Path
    rclone_remote: str
    log_level: str
    log_file: Path
    web_host: str
    web_port: int
    session_secret_file: Path
    cookie_secure: bool
    session_hours: int
    public_base_url: str
    setup_token_ttl_hours: int
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from: str
    smtp_use_tls: bool
    # Flockara unified identity (see flockara.py). All optional: with no shared
    # secret the whole feature stays inert and the legacy login is unchanged.
    flockara_shared_secret: str = ""
    flockara_origin: str = "https://flockara.com"
    flockara_internal_url: str = ""     # how this server reaches flockara.com; blank = the public origin
    jobportal_origin: str = "https://jobs.flockara.com"
    flockara_sso_allow_admin: bool = False
    # How many of the first shown search results get the canonical requirement
    # check inline (about 4 ms each, cached). A display and speed bound only:
    # which of them are worth an AI review is decided by Flockara, in one place
    # (tailorbird-web app/intelligence/config.py).
    fit_inline_top_n: int = 20

    @property
    def resolved_web_host(self) -> str:
        """`JOBPORTAL_WEB_HOST=tailscale` binds to this machine's tailnet
        address, looked up at start-up.

        Storing the literal IP would not survive a move to another server - the
        whole point of this project's config - and it changes if the machine is
        re-registered. Binding to the tailnet interface specifically, rather
        than 0.0.0.0, keeps the dashboard off any public interface the box has.
        """
        if self.web_host.lower() not in ("tailscale", "tailnet"):
            return self.web_host
        try:
            out = subprocess.run(
                ["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"JOBPORTAL_WEB_HOST=tailscale but tailscale could not be run: {exc}")
        address = (out.stdout or "").strip().splitlines()
        if out.returncode != 0 or not address:
            raise SystemExit(
                "JOBPORTAL_WEB_HOST=tailscale but this machine has no tailnet address "
                f"(`tailscale ip -4` said: {(out.stderr or out.stdout or '').strip()!r}). "
                "Run `tailscale up` first, or set an explicit host."
            )
        return address[0].strip()

    @property
    def user_agent(self) -> str:
        from . import __version__

        contact = f" (+mailto:{self.contact})" if self.contact else ""
        return f"job-portal/{__version__}{contact}"


def load() -> Config:
    return Config(
        db_path=_path(_str("JOBPORTAL_DB", "data/job_portal.db")),
        contact=_str("JOBPORTAL_CONTACT", ""),
        # Floor the politeness interval: these are other people's public
        # endpoints, and a mistyped 0 in .env would turn this into a hammer.
        host_min_interval=max(0.5, _float("JOBPORTAL_HOST_MIN_INTERVAL", 1.0)),
        http_timeout=_float("JOBPORTAL_HTTP_TIMEOUT", 30.0),
        http_retries=_int("JOBPORTAL_HTTP_RETRIES", 4),
        circuit_threshold=_int("JOBPORTAL_CIRCUIT_THRESHOLD", 5),
        circuit_cooldown=_float("JOBPORTAL_CIRCUIT_COOLDOWN", 300.0),
        # "auto" = the newest two crawls; a crawl id or a comma list pins them.
        cc_index=_str("JOBPORTAL_CC_INDEX", "auto"),
        # URLs per host per crawl, across all pages: a safety stop, not a sample size.
        discovery_limit=_int("JOBPORTAL_DISCOVERY_LIMIT", 250000),
        # New candidate boards verified per run (already known ones are always
        # re-verified). Verification is one polite request each, so a first run
        # over ~12,000 new candidates is spread across a few runs.
        discovery_new_per_run=_int("JOBPORTAL_DISCOVERY_NEW_PER_RUN", 4000),
        deactivate_after=_int("JOBPORTAL_DEACTIVATE_AFTER", 8),
        # Partial-sweep quarantine. If a sweep sees fewer than
        # drop_fraction * (this board's trusted count) postings, and the trusted
        # count was at least min_prev, the sweep is treated as truncated: its
        # postings are upserted but close_missing is held back and the board is
        # flagged suspect_partial until a later sweep confirms the drop. Floored
        # to (0, 1); 0 disables the guard entirely.
        sweep_partial_drop_fraction=min(1.0, max(0.0, _float("JOBPORTAL_SWEEP_PARTIAL_DROP_FRACTION", 0.6))),
        sweep_partial_min_prev=max(1, _int("JOBPORTAL_SWEEP_PARTIAL_MIN_PREV", 10)),
        # Parallel sweep (2026-09-26): one thread per ATS API host, plus
        # sync_tenant_shards threads each for Workday and iCIMS, whose customers
        # each have their own host. 1 restores the old one-board-at-a-time sweep.
        sync_workers=max(1, _int("JOBPORTAL_SYNC_WORKERS", 24)),
        sync_tenant_shards=max(1, _int("JOBPORTAL_SYNC_TENANT_SHARDS", 12)),
        # Rolling window, measured from when a posting was last seen live.
        # 0 disables expiry entirely.
        retention_days=_int("JOBPORTAL_RETENTION_DAYS", 7),
        # A board listing a role first published years ago is showing an
        # evergreen or forgotten req, not a live opening. Postings older than
        # this are never ingested and are purged if already stored. 0 = no cap.
        max_posting_age_days=_int("JOBPORTAL_MAX_POSTING_AGE_DAYS", 90),
        # Where scripts/backup.sh drops rotating copies; the cron target is
        # <repo>/backups. health.py checks the newest file's age here.
        backup_dir=_path(_str("JOBPORTAL_BACKUP_DIR", "backups")),
        # rclone remote:path for the encrypted off-box backup (scripts/
        # backup.sh). Empty = offsite disabled. health.py reads it to know
        # whether to expect an offsite copy at all.
        rclone_remote=_str("JOBPORTAL_RCLONE_REMOTE", ""),
        log_level=_str("JOBPORTAL_LOG_LEVEL", "INFO").upper(),
        log_file=_path(_str("JOBPORTAL_LOG_FILE", "logs/job_portal.log")),
        web_host=_str("JOBPORTAL_WEB_HOST", "127.0.0.1"),
        web_port=_int("JOBPORTAL_WEB_PORT", 8811),
        session_secret_file=_path(_str("JOBPORTAL_SESSION_SECRET_FILE", ".session_secret")),
        # False by default: the dashboard is served over plain http:// on the
        # tailnet (WireGuard already encrypts that hop), and a secure cookie
        # would never be sent, making login fail silently. Set it to 1 only if
        # an HTTPS proxy sits in front.
        cookie_secure=_bool("JOBPORTAL_COOKIE_SECURE", False),
        session_hours=_int("JOBPORTAL_SESSION_HOURS", 12),
        # Absolute origin used to build set-password links in emails and on the
        # admin page (e.g. https://jobs.flockara.com). Blank = derive from the
        # request, which is fine on the tailnet but yields http:// behind the
        # Cloudflare tunnel.
        public_base_url=_str("JOBPORTAL_PUBLIC_BASE_URL", "").rstrip("/"),
        # How long a one-time set-password / reset link stays valid.
        setup_token_ttl_hours=_int("JOBPORTAL_SETUP_TOKEN_TTL_HOURS", 48),
        # Account-request notifications (job_portal/mailer.py). Blank host
        # means unconfigured - is_configured() checks that, same pattern as
        # tailorbird-web's own mailer.
        smtp_host=_str("SMTP_HOST", ""),
        smtp_port=_int("SMTP_PORT", 587),
        smtp_user=_str("SMTP_USER", ""),
        smtp_password=_str("SMTP_PASSWORD", ""),
        smtp_from=_str("SMTP_FROM", ""),
        smtp_use_tls=_bool("SMTP_USE_TLS", True),
        flockara_shared_secret=_str("FLOCKARA_SHARED_SECRET", ""),
        flockara_origin=_str("FLOCKARA_ORIGIN", "https://flockara.com").rstrip("/"),
        flockara_internal_url=_str("FLOCKARA_INTERNAL_URL", "").rstrip("/"),
        jobportal_origin=_str("FLOCKARA_JOBPORTAL_ORIGIN", "https://jobs.flockara.com").rstrip("/"),
        flockara_sso_allow_admin=_bool("FLOCKARA_SSO_ALLOW_ADMIN", False),
        fit_inline_top_n=max(0, min(50, _int("JOBPORTAL_FIT_TOP_N", 20))),
    )
