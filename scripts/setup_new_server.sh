#!/usr/bin/env bash
# One-shot bring-up on a fresh box. Run from the repo root after cloning.
#
#   ./scripts/setup_new_server.sh
#
# Expects, next to the repo:  a restored .env  and (optionally) a
# data/job_portal.db copied from the old server. Neither is in git.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v python3 >/dev/null || { echo "python3 not found" >&2; exit 1; }

echo "==> venv"
[ -d venv ] || python3 -m venv venv
./venv/bin/pip -q install --upgrade pip
./venv/bin/pip -q install -r requirements.txt

echo "==> .env"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "    created .env from template - set JOBPORTAL_CONTACT before running"
fi

echo "==> database"
mkdir -p data logs
./manage.sh initdb          # idempotent: creates schema, or no-ops on a restored db

echo "==> sanity"
./manage.sh status

cat <<'EOF'

Next:
  - if this is a fresh install (no restored db): ./manage.sh discover
  - reinstall cron lines (see README.md "Scheduling")
  - point scripts/backup.sh at your backup location in cron
EOF
