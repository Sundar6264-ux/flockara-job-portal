# job-portal

Discovers ATS job boards broadly, sweeps their postings on a schedule, and
keeps one normalized SQLite store with full change and closure history.

Standalone service. It knows nothing about any consumer - another app (e.g.
`tailorbird-web`) reads the `postings` table, or later a read-only HTTP view
of it. The row shape of `postings` is the integration contract.

## Stack

Python 3.12+, one real dependency (`httpx`), SQLite in WAL mode, cron for
scheduling. No web server in this phase. Same operational shape as
`tailorbird-web` so one set of habits covers both.

## Setup

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env          # set JOBPORTAL_CONTACT at minimum
./manage.sh initdb
```

## Dashboard

```bash
./manage.sh start          # run it detached in the background
./manage.sh stop
./manage.sh restart
./manage.sh status         # dashboard state, then the data summary
```

`start` detaches fully (own session, reparented to init), so it outlives the
shell or tmux pane that launched it. `./manage.sh web` still runs it in the
foreground, which is what you want with `--reload` while changing templates.

`JOBPORTAL_WEB_HOST=tailscale` (the default in `.env.example`) binds to this
machine's Tailscale address, looked up at start-up - so the dashboard is
reachable from your tailnet devices and nothing else, and the setting still
works unchanged after a move to another server. `127.0.0.1` restricts it to the
machine itself.

**Two layers guard it.** Sign-on (below) is the first; the bind address is the
second and decides who can even reach the login page. Everyone on the tailnet
can reach it, including devices belonging to other accounts - use a Tailscale
ACL if that matters. Never put it on a port exposed with `tailscale funnel`;
Funnel publishes to the open internet, where the login would be the only thing
between the dashboard and everyone.

Sign in from the intro page, then search the stored postings: keyword (or title
only), words to exclude, location, company, companies to exclude, workplace
type, seniority, department, employment type, posting age, minimum salary, and
sort order. Load your resume to rank every result by fit. Tick
the ones you want and download them as a ZIP of `Company_Role.txt` job
descriptions, each carrying its apply link, named
`<count>_<date>_<candidate>.zip`. The **Refresh live data** button runs the same
sweep cron runs, in the background, with progress.

Fit scoring is TF-IDF cosine similarity computed locally - no API key, no cost,
no network call. It ranks a shortlist; it does not replace reading the JD.

### Accounts

The dashboard requires a login. Create one from the CLI - the generated password
is printed once and never stored in readable form:

```bash
./manage.sh user add sundar --admin      # prints the password
./manage.sh user list
./manage.sh user passwd sundar           # rotate it
./manage.sh user delete someone
```

Signed-in users also get this from the page itself: **Account** (change your
own display name/email/password) and, if you're an admin, **Admin** (create,
reset, promote/demote, delete accounts - the web version of the commands
above). **My Downloads** tracks which jobs you've already pulled into a ZIP
(auto-marked on export, toggle-able by hand) - not an application tracker,
just "have I already grabbed this one."

## Use

```bash
./manage.sh discover                       # mine Common Crawl + verify boards
./manage.sh discover --add greenhouse:stripe --no-common-crawl
./manage.sh sync                           # sweep every active board
./manage.sh sync --ats greenhouse
./manage.sh status                         # boards, postings, recent runs, failures
./manage.sh boards --all
./manage.sh postings --open --query "staff engineer" --limit 20
./manage.sh maintenance                    # repack legacy rows + VACUUM
```

## Staying up

Two crontab lines keep the dashboard running without anyone watching it. No
root, no systemd unit:

```cron
@reboot      sleep 15 && /home/sundar/job-portal/manage.sh boot >> /home/sundar/job-portal/logs/cron.log 2>&1
0 * * * *    /home/sundar/job-portal/manage.sh boot >> /home/sundar/job-portal/logs/cron.log 2>&1
```

Both call `boot`, which starts the dashboard **unless you stopped it on
purpose**, and is a silent no-op when it is already up. So:

| what happened | what `boot` does |
|---|---|
| reboot | starts it |
| crashed / OOM-killed | starts it, within an hour |
| `./manage.sh stop` | leaves it alone, indefinitely |
| already running | nothing |

`stop` writes `.run/web.disabled` and `start` removes it - that file is the
whole mechanism, and `./manage.sh status` tells you which state you are in.

The `sleep 15` on `@reboot` is not superstition: with
`JOBPORTAL_WEB_HOST=tailscale` the bind address comes from `tailscale ip -4`,
and at boot `tailscaled` may not have one yet. `boot` also waits up to 60s for
it on its own, so the line works either way.

## Scheduling

Installed 2026-09-04, serialized 2026-09-30 (`crontab -l`):

```cron
# daily: one locked chain, so purge and semantic-index run after the sync finishes
17 6 * * *    flock /home/sundar/job-portal/data/.pipeline.lock sh -c '/home/sundar/job-portal/manage.sh sync; /home/sundar/job-portal/manage.sh purge; /home/sundar/job-portal/manage.sh semantic-index' >> /home/sundar/job-portal/logs/cron.log 2>&1
# every 2 days
0 4 */2 * *   /home/sundar/job-portal/scripts/backup.sh /home/sundar/job-portal/backups 7 >> /home/sundar/job-portal/logs/cron.log 2>&1
1 1 * * 1,3,5 flock /home/sundar/job-portal/data/.pipeline.lock /home/sundar/job-portal/manage.sh discover >> /home/sundar/job-portal/logs/cron.log 2>&1
# weekly
30 5 * * 0    flock /home/sundar/job-portal/data/.pipeline.lock /home/sundar/job-portal/manage.sh maintenance >> /home/sundar/job-portal/logs/cron.log 2>&1
# hourly catch-up after a lost sync (no-op on a normal day)
25 * * * *    flock -n /home/sundar/job-portal/data/.pipeline.lock /home/sundar/job-portal/manage.sh catchup >> /home/sundar/job-portal/logs/cron.log 2>&1
```

`purge` runs 30 min after `sync` so both retention clocks (90-day posting age,
7-day last-seen) apply to what the sweep just refreshed. `backup` runs *before*
the sync, keeping 7 copies (~2 weeks at this cadence) - so a bad sync can't take
the newest backup down with it. `discover` (Mon/Wed/Fri) re-verifies every board
and mines Common Crawl for new ones; `maintenance` (weekly) repacks and VACUUMs.

## Migration

The entire portable state is three things: the SQLite file
(`data/job_portal.db`), `.env`, and this repo. See `MIGRATION_SOP.md`.

## Documentation

`CLAUDE.md` is the working reference - architecture, schema, every design
decision and its reasoning, and the connector-authoring guide.
