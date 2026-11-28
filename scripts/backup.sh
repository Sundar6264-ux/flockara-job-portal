#!/usr/bin/env bash
# Consistent hot backup of the job-portal database, with an optional encrypted
# off-box copy.
#
#   ./scripts/backup.sh [dest-dir] [keep-count]   # local backup (+ offsite if configured)
#   ./scripts/backup.sh --init-key                # create the offsite encryption key, once
#
# LOCAL: sqlite3's online .backup takes a consistent snapshot even while a
# sync/discover is writing. The copy is verified (PRAGMA quick_check + a row
# count) before anything else happens - a backup that does not open is worse
# than useless because it hides that there is no backup. Keeps the newest
# `keep-count` copies (default 7).
#
# OFFSITE (only when JOBPORTAL_RCLONE_REMOTE is set): the verified archive is
# gpg-symmetric-encrypted with the key from JOBPORTAL_BACKUP_PASSPHRASE_FILE
# and pushed to that rclone remote, then the remote is pruned to
# JOBPORTAL_OFFSITE_KEEP (default 14). On success a stamp is written to
# <dest>/.offsite_last so `job_portal health` can report the age. If the key
# file does not exist the offsite step is SKIPPED with a warning rather than
# uploading plaintext - run `./scripts/backup.sh --init-key` first.
#
# Cron runs the local form every 2 days, BEFORE the morning sync, so the
# newest backup is the last-known-good from before that sync:
#   0 4 */2 * *  /home/sundar/job-portal/scripts/backup.sh /home/sundar/job-portal/backups 3
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"

# Cron does not load .env; read it so JOBPORTAL_* config lives in one place,
# the same file config.py reads. Matches python-dotenv's default: a value
# already in the real environment wins, .env only fills the gaps.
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
OFFSITE_KEEP="${JOBPORTAL_OFFSITE_KEEP:-14}"

# --- one-time key setup ----------------------------------------------------
if [ "${1:-}" = "--init-key" ]; then
    if [ -f "$PASSPHRASE_FILE" ]; then
        echo "key already exists at $PASSPHRASE_FILE - refusing to overwrite it." >&2
        echo "(delete it by hand only if you are certain no offsite backup depends on it.)" >&2
        exit 1
    fi
    ( umask 077; head -c 45 /dev/urandom | base64 | tr -d '\n' > "$PASSPHRASE_FILE" )
    chmod 600 "$PASSPHRASE_FILE"
    cat <<EOF

  Wrote a new offsite-backup encryption key to:
      $PASSPHRASE_FILE

  ================  COPY THIS KEY SOMEWHERE SAFE NOW  ================
  Every offsite backup is encrypted with it. If this box is lost and
  you do not have this key, the offsite backups CANNOT be decrypted.
  Put it in a password manager, and record it in MIGRATION_SOP.md's
  restore steps. It is gitignored and never leaves this machine on
  its own.
  =================================================================

EOF
    exit 0
fi

[ -f "$DB" ] || { echo "no db at $DB" >&2; exit 1; }

DEST="${1:-backups}"
KEEP="${2:-7}"
mkdir -p "$DEST"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$DEST/job_portal-$STAMP.db"

# --- snapshot ------------------------------------------------------------
./venv/bin/python - "$DB" "$OUT" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src); d = sqlite3.connect(dst)
with d:
    s.backup(d)
s.close(); d.close()
PY

# --- verify before trusting it -----------------------------------------
./venv/bin/python - "$OUT" <<'PY'
import sqlite3, sys
path = sys.argv[1]
conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
try:
    rows = conn.execute("PRAGMA quick_check").fetchall()
    if rows != [("ok",)]:
        print(f"  quick_check failed: {rows[:5]}", file=sys.stderr)
        sys.exit(1)
    postings = conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]
    boards = conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0]
    if postings <= 0 or boards <= 0:
        print(f"  suspicious backup: postings={postings} boards={boards}", file=sys.stderr)
        sys.exit(1)
    print(f"  verified: quick_check ok, {postings} postings across {boards} boards")
finally:
    conn.close()
PY

gzip -f "$OUT"
GZ="$OUT.gz"
echo "wrote $GZ  (keeping newest $KEEP locally)"

# Prune local copies. Only AFTER the new one landed and verified, so a run that
# dies mid-backup never leaves fewer than KEEP good copies.
ls -1t "$DEST"/job_portal-*.db.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f

# --- offsite (opt-in) -------------------------------------------------
[ -n "$RCLONE_REMOTE" ] || exit 0

if [ ! -x "$RCLONE_BIN" ]; then
    RCLONE_BIN="$(command -v rclone || true)"
fi
if [ -z "$RCLONE_BIN" ] || [ ! -x "$RCLONE_BIN" ]; then
    echo "warning: JOBPORTAL_RCLONE_REMOTE is set but rclone was not found - offsite copy SKIPPED" >&2
    exit 0
fi
if [ ! -f "$PASSPHRASE_FILE" ]; then
    echo "warning: no encryption key at $PASSPHRASE_FILE - offsite copy SKIPPED" >&2
    echo "         run: ./scripts/backup.sh --init-key" >&2
    exit 0
fi

RCLONE=( "$RCLONE_BIN" )
[ -n "$RCLONE_CONFIG" ] && RCLONE+=( --config "$RCLONE_CONFIG" )

ENC="$GZ.gpg"
gpg --batch --yes --quiet --no-symkey-cache \
    --symmetric --cipher-algo AES256 --compress-algo none \
    --passphrase-file "$PASSPHRASE_FILE" \
    -o "$ENC" "$GZ"

"${RCLONE[@]}" copy "$ENC" "$RCLONE_REMOTE/" --no-traverse
echo "offsite: pushed $(basename "$ENC") to $RCLONE_REMOTE"

# Prune the remote to the newest OFFSITE_KEEP. The timestamp filenames sort
# chronologically, so "all but the last N" (GNU head -n -N) is what to delete.
while IFS= read -r old; do
    [ -n "$old" ] || continue
    "${RCLONE[@]}" deletefile "$RCLONE_REMOTE/$old" 2>/dev/null && echo "offsite: pruned $old"
done < <("${RCLONE[@]}" lsf "$RCLONE_REMOTE/" --include 'job_portal-*.db.gz.gpg' 2>/dev/null \
            | sort | head -n "-$OFFSITE_KEEP")

rm -f "$ENC"   # it is in the remote now; the local plaintext .gz stays for a fast local restore
date -u +%Y-%m-%dT%H:%M:%SZ > "$DEST/.offsite_last"
