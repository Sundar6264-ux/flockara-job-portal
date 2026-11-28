#!/usr/bin/env bash
# Prove the offsite backups can actually be restored. Pulls the newest
# encrypted archive from the rclone remote, decrypts it, opens it read-only,
# runs an integrity check, and compares its row counts to the live database.
# Changes nothing - writes only to a temp dir it deletes on exit.
#
#   ./scripts/restore_drill.sh
#
# Exit 0 = a restore would work. Non-zero = it would not; look at the output.
# Run it by hand every so often, or from a monthly cron.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"

_load_env() {
    local f="$1" line k v
    [ -f "$f" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*) continue ;; esac
        k=${line%%=*}; v=${line#*=}
        k=${k// /}
        [ -n "$k" ] || continue
        if [ -n "${!k:-}" ]; then continue; fi
        case "$v" in
            \"*\") v=${v#\"}; v=${v%\"} ;;
            \'*\') v=${v#\'}; v=${v%\'} ;;
        esac
        export "$k=$v"
    done < "$f"
}
_load_env "$ROOT/.env"

DB="${JOBPORTAL_DB:-data/job_portal.db}"
PASSPHRASE_FILE="${JOBPORTAL_BACKUP_PASSPHRASE_FILE:-$ROOT/.backup_passphrase}"
RCLONE_BIN="${JOBPORTAL_RCLONE_BIN:-$ROOT/bin/rclone}"
RCLONE_REMOTE="${JOBPORTAL_RCLONE_REMOTE:-}"
RCLONE_CONFIG="${JOBPORTAL_RCLONE_CONFIG:-}"

[ -n "$RCLONE_REMOTE" ] || { echo "JOBPORTAL_RCLONE_REMOTE is not set - nothing to drill" >&2; exit 1; }
[ -f "$PASSPHRASE_FILE" ] || { echo "no key at $PASSPHRASE_FILE - cannot decrypt" >&2; exit 1; }
[ -x "$RCLONE_BIN" ] || RCLONE_BIN="$(command -v rclone || true)"
[ -n "$RCLONE_BIN" ] && [ -x "$RCLONE_BIN" ] || { echo "rclone not found" >&2; exit 1; }

RCLONE=( "$RCLONE_BIN" )
[ -n "$RCLONE_CONFIG" ] && RCLONE+=( --config "$RCLONE_CONFIG" )

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

NEWEST="$("${RCLONE[@]}" lsf "$RCLONE_REMOTE/" --include 'job_portal-*.db.gz.gpg' | sort | tail -1)"
[ -n "$NEWEST" ] || { echo "no offsite backups found at $RCLONE_REMOTE" >&2; exit 1; }
echo "newest offsite archive: $NEWEST"

"${RCLONE[@]}" copyto "$RCLONE_REMOTE/$NEWEST" "$TMP/$NEWEST"
gpg --batch --yes --quiet --no-symkey-cache --passphrase-file "$PASSPHRASE_FILE" \
    -o "$TMP/restored.db.gz" -d "$TMP/$NEWEST"
gunzip "$TMP/restored.db.gz"

./venv/bin/python - "$TMP/restored.db" "$DB" <<'PY'
import sqlite3, sys
restored, live = sys.argv[1], sys.argv[2]

r = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
check = r.execute("PRAGMA integrity_check").fetchall()
if check != [("ok",)]:
    print(f"  FAIL integrity_check: {check[:5]}", file=sys.stderr)
    sys.exit(1)

def counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("postings", "boards", "runs")}

rc = counts(r)
r.close()
print(f"  restored: integrity_check ok, {rc}")

try:
    l = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
    lc = counts(l)
    l.close()
except sqlite3.Error as e:
    print(f"  (live db not readable for comparison: {e})")
    sys.exit(0)

print(f"  live:     {lc}")
# The backup predates recent activity, so fewer rows is normal; a lot fewer,
# or more, is not.
p_ratio = rc["postings"] / max(1, lc["postings"])
if not (0.80 <= p_ratio <= 1.05):
    print(f"  FAIL: restored postings are {p_ratio:.0%} of live - out of expected range", file=sys.stderr)
    sys.exit(1)
print(f"  postings ratio restored/live = {p_ratio:.1%} - within range")
PY

echo "RESTORE DRILL PASSED"
