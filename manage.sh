#!/usr/bin/env bash
# One entry point for cron, operators and the dashboard process.
#
#   ./manage.sh start|stop|restart      run the dashboard detached in the background
#   ./manage.sh boot                    start it UNLESS it was stopped by hand
#                                       (what @reboot and the keep-alive call;
#                                        a no-op when it is already running)
#   ./manage.sh status                  dashboard state, then the data summary
#   ./manage.sh <anything else>         passed straight to `python -m job_portal`
#                                       (initdb, discover, sync, purge, maintenance,
#                                        boards, postings, user, web, ...)
#
# `start` fully detaches the server (setsid, own session, reparented to init) so
# it outlives the shell, tmux pane or agent session that launched it.
#
# `stop` also records that you meant it, in .run/web.disabled. `boot` respects
# that file and does nothing while it exists, so a reboot or a crash brings the
# dashboard back but a deliberate stop stays stopped until you `start` again.
set -euo pipefail
cd "$(dirname "$0")"

PY=./venv/bin/python
RUN_DIR=.run
PID_FILE="$RUN_DIR/web.pid"
# Records that the dashboard was stopped ON PURPOSE. Its presence is the only
# thing that keeps `boot` from starting the server, so a crash or a reboot
# brings it back while a deliberate `stop` stays stopped.
DISABLED_FILE="$RUN_DIR/web.disabled"
LOG_FILE=logs/web.log
# Matches the server process. A `setsid nohup ... -m job_portal web` launcher
# matches this too, which is exactly why the listening socket - not this
# pattern - is the source of truth for "which process is the dashboard".
PATTERN="[m] job_portal web"

mkdir -p "$RUN_DIR" logs

# Resolve host:port through the app's own config so JOBPORTAL_WEB_HOST=tailscale
# is looked up the same way the server itself does it.
web_url() {
  local hostport
  if hostport=$("$PY" -c "from job_portal import config; c=config.load(); print(f'{c.resolved_web_host}:{c.web_port}')" 2>/dev/null); then
    printf 'http://%s' "$hostport"
  else
    printf ''
  fi
}

# The PID actually listening on the configured port. This is the authoritative
# answer to "is the dashboard up, and which process is it" - a pidfile can be
# stale and a command-line pattern also matches the launcher that spawned the
# server, which is how an earlier version of this script came to kill the
# wrapper and report success while the server kept running.
listener_pid() {
  local port; port=$("$PY" -c "from job_portal import config; print(config.load().web_port)" 2>/dev/null || true)
  [ -z "$port" ] && return 0
  ss -ltnp 2>/dev/null | awk -v p=":$port\$" '
    $4 ~ p { if (match($0, /pid=[0-9]+/)) print substr($0, RSTART+4, RLENGTH-4) }' | head -1
  return 0
}

# Echo the running server's PID, or nothing. Port first, then the pidfile, then
# a process scan - so a server started by hand is still managed.
web_pid() {
  local pid; pid=$(listener_pid)
  if [ -n "$pid" ]; then printf '%s' "$pid"; return 0; fi
  if [ -f "$PID_FILE" ]; then
    pid=$(cat "$PID_FILE" 2>/dev/null || true)
    # `kill -0` alone is not enough: the pidfile outlives a reboot, and after one
    # the kernel hands those numbers back out. A stale pid that happens to name
    # some unrelated live process would make boot believe the dashboard is up
    # and skip starting it - the exact failure the reboot is meant to test.
    # Confirm the process really is this server before trusting the number.
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null \
       && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "job_portal"; then
      printf '%s' "$pid"; return 0
    fi
  fi
  pid=$(pgrep -f "$PATTERN" 2>/dev/null | head -1 || true)
  [ -n "$pid" ] && printf '%s' "$pid"
  return 0
}

cmd_start() {
  rm -f "$DISABLED_FILE"        # starting is an explicit "I want this running"
  local pid; pid=$(web_pid)
  if [ -n "$pid" ]; then
    echo "already running (pid $pid) at $(web_url)"
    return 0
  fi

  if [ "$("$PY" -m job_portal user list 2>/dev/null | head -1)" = "No accounts yet. Create one with:  ./manage.sh user add <name> --admin" ]; then
    echo "warning: no accounts exist yet - nobody can sign in."
    echo "         create one with: ./manage.sh user add <name> --admin"
  fi

  _spawn
}

_spawn() {
  # With JOBPORTAL_WEB_HOST=tailscale the bind address comes from `tailscale
  # ip -4`, and at boot tailscaled may not have one yet - so wait rather than
  # losing an @reboot start to a race nobody is watching.
  local pid url
  url=$(web_url)
  if [ -z "$url" ]; then
    echo -n "waiting for the bind address to resolve"
    for _ in $(seq 1 30); do
      sleep 2; url=$(web_url)
      if [ -n "$url" ]; then echo " ok"; break; fi
      echo -n "."
    done
    [ -z "$url" ] && { echo; echo "could not resolve JOBPORTAL_WEB_HOST (is tailscaled up?)" >&2; return 1; }
  fi

  # setsid puts it in its own session; </dev/null and the redirects detach it
  # from this terminal entirely, so closing the shell cannot take it down.
  setsid nohup "$PY" -m job_portal web >> "$LOG_FILE" 2>&1 < /dev/null &

  # Don't claim success until it actually answers, and take the PID from the
  # listening socket rather than from $! (which may be the setsid launcher).
  for _ in $(seq 1 25); do
    sleep 1
    if [ -n "$url" ] && curl -sf --max-time 2 "$url/health" >/dev/null 2>&1; then
      pid=$(web_pid)
      echo "$pid" > "$PID_FILE"
      echo "started (pid $pid) at $url"
      return 0
    fi
  done
  echo "failed to start within 25s - last lines of $LOG_FILE:" >&2
  tail -15 "$LOG_FILE" >&2
  return 1
}

cmd_stop() {
  # Remember the intent, so @reboot and the keep-alive leave it alone.
  date -u +"stopped by hand at %Y-%m-%dT%H:%M:%SZ" > "$DISABLED_FILE"
  local pid; pid=$(web_pid)
  if [ -z "$pid" ]; then
    rm -f "$PID_FILE"
    echo "not running"
    return 0
  fi
  local first="$pid"
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 10); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "did not stop on SIGTERM, sending SIGKILL"
    kill -9 "$pid" 2>/dev/null || true
    sleep 1
  fi

  # Sweep up anything else answering to the same name (a launcher wrapper, or a
  # second server someone started by hand) so "stopped" means the port is free.
  local leftover
  leftover=$(pgrep -f "$PATTERN" 2>/dev/null || true)
  if [ -n "$leftover" ]; then
    echo "$leftover" | xargs -r kill 2>/dev/null || true
    sleep 1
    leftover=$(pgrep -f "$PATTERN" 2>/dev/null || true)
    [ -n "$leftover" ] && echo "$leftover" | xargs -r kill -9 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
  echo "stopped (pid $first)"
}

# What @reboot and the keep-alive call. Starts the dashboard unless it was
# stopped by hand, and is a no-op when it is already running - so it is safe to
# run on a timer as a poor man's supervisor.
cmd_boot() {
  if [ -f "$DISABLED_FILE" ]; then
    echo "not starting: $(cat "$DISABLED_FILE" 2>/dev/null || echo 'stopped by hand')"
    echo "  (./manage.sh start clears this)"
    return 0
  fi
  local pid; pid=$(web_pid)
  if [ -n "$pid" ]; then
    return 0                    # already up; stay quiet so cron mail stays empty
  fi
  # Deliberately not cmd_start: that would clear the disabled flag, and here we
  # have only established that it is absent.
  echo "dashboard is down and not disabled - starting it"
  _spawn
}

cmd_web_status() {
  local pid; pid=$(web_pid)
  local url; url=$(web_url)
  local boots="autostart on"
  [ -f "$DISABLED_FILE" ] && boots="autostart OFF - $(cat "$DISABLED_FILE" 2>/dev/null)"
  if [ -z "$pid" ]; then
    echo "dashboard  stopped   $boots"
    echo "           start it with: ./manage.sh start"
    return 0
  fi
  local health="not answering"
  if [ -n "$url" ] && curl -sf --max-time 3 "$url/health" >/dev/null 2>&1; then
    health="healthy"
  fi
  local up; up=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ' || true)
  echo "dashboard  running  pid $pid  up ${up:-?}  $health  $url"
  echo "           $boots"
}

case "${1:-}" in
  start)    cmd_start ;;
  stop)     cmd_stop ;;
  restart)  cmd_stop; cmd_start ;;
  boot)     cmd_boot ;;
  status)
    # Keep passing through to `job_portal status` (cron and the docs rely on it);
    # just lead with the process state, which is the other half of "how is it?".
    cmd_web_status
    echo
    exec "$PY" -m job_portal status
    ;;
  "" | -h | --help | help)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    echo
    exec "$PY" -m job_portal --help
    ;;
  *)        exec "$PY" -m job_portal "$@" ;;
esac
