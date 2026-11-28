# job-portal - internal documentation

Discovers ATS job boards across the internet, sweeps their postings on a
schedule, and maintains one normalized SQLite store with full change and
closure history. Python 3.12+, one runtime dependency (`httpx`), SQLite (WAL),
cron. No web server yet.

This file is the living reference. `README.md` is the quickstart;
`MIGRATION_SOP.md` is the move-to-a-new-server runbook.

Box-level infrastructure this app shares with the other Flockara apps (the
`flockara.com` domain, the Cloudflare Tunnel that serves `jobs.flockara.com`,
SSH over that tunnel, the iCloud custom-domain email setup, and the
reboot-autostart cron pattern) is documented once, in
`/home/sundar/flockara-infra/CLAUDE.md`, rather than copied into each app's
own file. Tailorbird's own internals are in `/home/sundar/tailorbird-web/
CLAUDE.md` and the `docs/` directory it indexes.

## Scheduling (installed 2026-09-04)

The data pipeline runs from the user crontab. `logs/cron.log` is the combined
output; `manage.sh` routes every non-lifecycle word straight to the CLI.

```cron
# All pipeline jobs share one lock (data/.pipeline.lock), so they never overlap:
# a discovery that runs long makes the sync wait instead of racing it (2026-09-30).
# daily: sync, then purge, then semantic-index, in that order. Purge used to run
# at 06:47 while the sync (4h at 11k boards) was still going, and semantic-index
# at 09:47 missed postings the sync had not reached yet.
17 6 * * *    flock data/.pipeline.lock sh -c 'manage.sh sync; manage.sh purge; manage.sh semantic-index'
# every 2 days (04:00, before the 06:17 sync so the newest backup predates it)
# (retired 2026-10-26) scripts/backup.sh: the box-wide full_backup.sh covers Job Portal now (nightly daily archive = its own tables, Sunday full = the whole database, both copied to iCloud); health.py's backup check reads ~/full-backups
# Mon/Wed/Fri 01:01: re-verify boards the sync did not just prove alive, and mine
# Common Crawl for new ones. Boards swept successfully in the last 24h are skipped.
1 1 * * 1,3,5 flock data/.pipeline.lock manage.sh discover
30 5 * * 0    flock data/.pipeline.lock manage.sh maintenance  # purge + repack + VACUUM
# hourly: re-run the daily chain if the last full sync is over 24.5h old (a reboot
# or crash lost it). -n skips, never queues, while any pipeline job holds the lock.
25 * * * *    flock -n data/.pipeline.lock manage.sh catchup
```

Logs of every app on the box rotate weekly (or past 20 MB) from
`/home/sundar/flockara-infra/logrotate.conf`, run daily at 03:40 from the same crontab.

**Cadence, and why the times.** `discover` and `backup` each run every ~2 days
(the user's call - board coverage stays fresher, and there is no monetary cost,
only ~2 h of a 1%-CPU process and a few hundred MB of tiny JSON). `discover` at
01:01 Mon/Wed/Fri: a ~2 h run at `DISCOVERY_LIMIT=5000` clears by ~03:00, ahead
of `backup` at 04:00 and the 06:17 `sync`. `backup` runs *before* the sync on
purpose - if a sync ever corrupts the store, the newest backup is the
last-known-good from before it. `maintenance` stays weekly: its VACUUM rewrites
the entire file under an exclusive lock, and a week of churn is the right amount
to reclaim in one pass - daily would be a daily full-file rewrite for nothing.

Two crontab blocks precede these: the `@reboot` + hourly `boot` lines for
job-portal, tailorbird-web and resume-pipeline (see "Operational notes"), and
tailorbird-web's own three cron jobs. All were preserved; the pre-change
crontab is in `backups/crontab.<stamp>.txt`.

## Discovery breadth (widened 2026-09-04)

`JOBPORTAL_DISCOVERY_LIMIT` went from 500 to **5000**. Measured token yield per
Common Crawl host at each limit, same crawl index:

| host | @500 | @5000 |
|---|---|---|
| boards.greenhouse.io | 38 | 358 |
| job-boards.greenhouse.io | 52 | 660 |
| jobs.lever.co | 60 | 626 |
| jobs.ashbyhq.com | 160 | 768 |
| apply.workable.com | 191 | 1680 |
| jobs.smartrecruiters.com | 55 | 447 |
| **candidate tokens** | **556** | **~4,185** (386 known + 3,799 new) |

Ashby and Workable's index queries returned fewer rows than the limit, so those
two are near-exhausted at 5000; the other four still have headroom. `discover`
is rate-limited to 1 req/sec per host on purpose, so a full run at this limit is
~2 h - which is why it moved to a Sunday small-hours slot (above).

**The circuit-breaker legacy this clears.** Before 2026-09-04 the only full
Common Crawl discovery ever run was run #7 (2026-09-02T08:39), which predated
the 404-doesn't-trip-the-breaker fix in `1e473cf`. A run of dead Lever tokens
opened `api.lever.co`'s breaker and every token behind it was skipped as
transient, leaving Lever with 2 boards when ~8 of 25 sampled tokens verify live.
Greenhouse and Ashby were in that same run. The 2026-09-04 re-run is the first
clean full pass.

## What it is, and the one boundary that matters

job-portal is a **standalone data source**. It has no knowledge of any
consumer. Another app - `tailorbird-web` is the intended first one - reads the
`postings` table directly (same host) or, later, a read-only HTTP view of it.

**The `postings` row shape is the integration contract.** Add columns freely;
never remove or repurpose one. `job_portal/models.py::JobPosting` is the
in-code form of that contract and every connector produces it.

Direction is one-way: consumers pull from job-portal. job-portal never calls
out to a consumer, never triggers work in one, never imports one. Its
dependency graph stays empty on purpose - that is what lets the two apps
migrate, restart, and exist independently.

## Shared fit intelligence with Flockara (added 2026-09-21)

Flag `fit_intelligence` in `FLOCKARA_FLAGS` (same syntax as tailorbird-web's).
`job_portal/matching/` is now the canonical fit engine for both apps, and
Flockara (tailorbird-web) pulls fits from it through one signed endpoint,
`POST /flockara/fit` (derived secret `fit`); no Flockara code is imported.
Like the existing "Tailor and add to queue" hand-off, the review request below
is an outbound call to Flockara, optional and flag gated: with the flag off, or
Flockara down, Job Portal behaves exactly as before. With the flag on and a resume loaded, the first `JOBPORTAL_FIT_TOP_N`
(20) search results get the canonical requirement check inline (local, about
4 ms a pair, cached) and a verdict chip; the pairs are offered to Flockara for
an optional AI review on a background thread, so search never waits. Opening a
job shows a "Fit for your resume" panel. Reviews come back over the existing
back channel (`fit_enrichment`) into `fit_ai_enrichment`. Job Portal itself
still never calls a model. Details: `job_portal/matching/README.md` and
`/home/sundar/tailorbird-web/docs/fit-intelligence.md`.

Since 2026-09-22 this runs fit engine v2 (`matching/engine_v2.py`): chips say
"Preliminary:" (local rules) or "Verified:" (after Flockara's Claude check of the
top five, an opened job, or a job sent to tailoring), results are re-ranked by
fit when the flag is on, and a status banner says when verification is paused
(key locked, daily cap, provider down). Anything not verified is offered again
on the next search. `matching/corpus/token_df.json` must ship with the code
(the repo ignores `data/` directories, so it lives in `corpus/`).

## Layout

```
job_portal/
  __main__.py / cli.py     argparse entry point; `python -m job_portal ...`
  config.py                all settings from env (.env); paths relative to repo root
  db.py                    sqlite connect() + init_db() + transaction() helper
  schema.sql               applied idempotently on every run
  models.py                JobPosting - the normalized record + content_hash()
  geo.py                   infer_countries(): rule-based country from locations
  http.py                  the one shared HTTP client (see "Reliability")
  util.py                  utcnow(), html_to_text(), setup_logging()
  store.py                 every SQL statement against boards/postings/runs
  sync.py                  run_sync(): sweep active boards, upsert, close missing
  discovery/
    __init__.py            run_discovery(): expand + re-verify the boards table
    commoncrawl.py         mine the Common Crawl URL index for candidate tokens
  accounts.py              users table: scrypt hashing, create/verify, auth_version
  auth.py                  signed session cookie (slug + auth_version) + secret file
  setup_tokens.py          one-time set-password / reset links (hashed, single-use)
  health.py                pipeline health model behind /health and `job_portal health`
  search.py                dashboard queries + TF-IDF resume scoring
  resume.py                text extraction from .txt / .docx / .pdf uploads
  export.py                ZIP bundle of selected job descriptions
  web.py                   FastAPI dashboard (read-mostly; one write path)
  templates/ static/       Jinja templates + CSS/JS, no CDN, works offline
  connectors/
    base.py                Connector protocol, BoardInfo, shared helpers
    greenhouse.py lever.py ashby.py    one module per ATS
    __init__.py            CONNECTORS registry keyed by the `ats` string
scripts/
  backup.sh                verified hot sqlite .backup + rotation; optional
                            encrypted rclone push offsite (see "Backups")
  restore_drill.sh         pull the newest offsite archive, decrypt, integrity
                            -check it, compare row counts to the live db
  setup_new_server.sh      fresh-box bring-up
bin/                       gitignored; holds the rclone binary (re-download on
                            a new box - see MIGRATION_SOP.md)
```

## Data model (`schema.sql`)

- **`boards`** - one row per verified board. `(ats, token)` unique. Rows are
  **never deleted**; a board that stops verifying gets `consecutive_failures`
  incremented and, past `JOBPORTAL_DEACTIVATE_AFTER`, `active = 0`. History
  matters and a board going quiet for a month is normal.
- **`postings`** - the normalized records. Identity is
  `(source_ats, board_token, external_id)`. `content_hash` is a SHA-256 over
  the *meaningful* fields only (`models.HASHED_FIELDS` - title, locations,
  description text, comp, etc.), never over `last_seen_at` or bookkeeping, so
  re-seeing an unchanged posting is free. `status` is `open` | `closed` with
  `closed_at`. `raw_json` keeps the source record for reprocessing.
  `dedupe_fingerprint` (added 2026-09-11) is a separate hash over
  company+title+employment_type+source_ats+description only - deliberately
  excluding `locations`/`apply_url`/`canonical_url`, unlike `content_hash` -
  so `search.py` can cluster the same role's location/requisition variants
  into one ranked result; see "Duplicate location/requisition postings
  dominated results" under "Fit scoring" below for the full fix.
- **`posting_revisions`** - append-only. One row each time a live posting's
  `content_hash` changes, with `changed_fields` (JSON list). Lean by design:
  hash + field names + timestamp, not a copy of the old description.
- **`runs`** - one row per `sync`/`discover` invocation: counts + `notes`
  JSON holding `{params, errors[]}`. This is the operational history `status`
  reads.
- **`postings.workplace_type`** - `remote` | `hybrid` | `onsite` | NULL. Added
  because `remote` alone could not be trusted: Ashby's `isRemote` is true for
  hybrid roles as well, which mislabelled 871 postings as remote. `remote` is
  now true only for fully remote, and NULL genuinely means "the board never
  said" - which is most of Greenhouse.
- **`http_cache`** - ETag / Last-Modified per URL for conditional GETs.
  `body` is zlib-compressed (board payloads run to 10 MB; they compress ~8x
  and are only ever read back to answer a 304). Travels with the DB; stale
  entries cost one full re-fetch, nothing worse.

### On-disk size

`postings.raw_json` (zlib(json) of the source record, kept for forensics on
postings that later close) and `http_cache.body` are both compressed. Even so
the two description columns dominate: `description_html` + `description_text`
are ~14 KB/posting and not compressed because a consumer reads them straight
from the table. Expect very roughly 20 KB per open posting. `maintenance`
(repack any legacy-format rows + `VACUUM`) is the periodic cleanup; aging out
closed postings is the lever for real growth control (Phase 2).

## Sync (`sync.py`)

`run_sync` sweeps every active board (optionally filtered by `--ats` /
`--board`). Per board, **inside its own transaction**:

1. `connector.list_postings()` yields every currently-listed posting.
2. Each is `upsert_posting()`ed -> `new` / `changed` / `unchanged`. A
   `changed` also writes a `posting_revisions` row.
3. `close_missing()` flips any still-`open` posting on that board that was
   **not** seen this sweep to `closed`.
4. `record_sweep_result(ok=True)` resets the failure counter.

If the board raises partway, the transaction rolls back untouched and
`record_sweep_result(ok=False)` runs in its own transaction. **A failed fetch
never looks like a board full of closed jobs** - `close_missing` only runs
after a complete successful listing. One board's failure never sinks the run.

Idempotent: re-running after a crash converges to the same state. Verified in
development - a second immediate `sync` reports `new=0 changed=0 closed=0`.

### Guards that stop a bad sweep destroying data

Four failure modes would silently wreck the store, so all four are blocked:

- **A failed fetch is never a board full of closed jobs.** `close_missing` runs
  only after a complete successful listing; any exception rolls the board's
  transaction back untouched.
- **An empty board is not believed the first time.** An HTTP 200 carrying
  `{"jobs": []}` is indistinguishable from a board that genuinely emptied
  overnight, but for a board that had postings yesterday it is far more often an
  ATS glitch - and acting on it closes every job at once. A sweep that returns
  zero postings for a board whose stored `job_count` is greater than zero skips
  closure and logs it (`boards_empty_guarded` in the run stats). That run
  records `job_count = 0`, so a genuinely empty board closes out on the next
  sweep.
- **A sweep that shrinks a board too far is quarantined, not acted on.** The
  empty guard only catches a listing that came back with *nothing*. A partial
  one - an ATS pagination change, a mid-walk timeout a connector swallowed with
  a bare `return`, a parser regression - can hand back 20 postings for a
  700-posting board, and `close_missing` would then bury the other 680. So when
  a sweep sees fewer than `JOBPORTAL_SWEEP_PARTIAL_DROP_FRACTION` (default 0.6)
  times the board's trusted `job_count`, and that count was at least
  `JOBPORTAL_SWEEP_PARTIAL_MIN_PREV` (default 10), the fetched postings are
  still upserted but `close_missing` is held, the board is flagged
  `sweep_status = 'suspect_partial'` (with a reason and timestamp), and
  `job_count` is left at the trusted value so the next sweep still compares
  against the real baseline. `boards_suspect_partial` in the run stats and a
  "boards holding closures" section in `status` surface it. Recovery is
  automatic: a later sweep that comes back healthy closes normally and clears
  the flag, and a board that returns the *same* low count on a second
  consecutive sweep is taken as a real shrink (a transient glitch would not
  reproduce the number) and allowed through - the same escape hatch the empty
  guard gets from recording `job_count = 0`. `record_sweep_health` in
  `store.py` writes the four `boards` columns
  (`sweep_status`, `sweep_status_reason`, `sweep_status_at`,
  `last_observed_count`).
- **A board whose own endpoint 404s does not leave its postings open with
  dead apply links for a week (added 2026-09-11).** The three guards above
  all protect against a *listing* that looks wrong; none of them cover a
  board that has genuinely vanished - a company removing or renaming its
  careers page 404s on the very first request, which raises `NotFound`
  before any listing exists to evaluate, and the existing "a failed fetch
  never closes anything" rule then left that board's postings open until the
  `JOBPORTAL_RETENTION_DAYS` purge eventually caught them by `last_seen_at`
  age - up to 7 days of dead links live on the site. Real incident: a
  company's Workable and Ashby boards 404'd for 5 and 3 days respectively,
  25 stale postings still showing "open" the whole time. Fixed the same way
  discovery already trusts a single 404 to drop a brand-new candidate token
  - but for a board already in the store, only after it happens **twice
  running** (`boards.last_failure_kind`, set to `'not_found'` on a `NotFound`
  sweep and cleared to NULL by any successful one; a *different* kind of
  failure in between sets it to `'other'` and breaks the streak rather than
  confirming). The second consecutive `NotFound` closes every open posting
  on that board immediately (`close_missing(conn, ats, token, [])`) instead
  of waiting out the retention window. `boards_confirmed_gone` in the run
  stats and notes, and a `confirmed_gone` count in `health.py`'s `boards`
  check, surface it. The two boards from the real incident were closed by
  hand the same day this shipped (`sync --board <token>` run twice) rather
  than waiting for the next two cron cycles.

### Incremental

Greenhouse and Lever expose a per-posting timestamp; Ashby does not. Phase 1
sweeps the full board every time and diffs on `content_hash` regardless -
correct for all three, and cheap because the shared client's conditional GET
turns an unchanged board into a `304`. True timestamp-filtered incremental is
a Phase 2 optimization, not a correctness need.

## Discovery (`discovery/`)

"Get the endpoints automatically" - there is no ATS-published customer
directory, so discovery is crawl-and-verify:

1. **Seed** - `commoncrawl.py` queries the Common Crawl URL index
   (`https://index.commoncrawl.org/{index}-index?url={host}/*&output=json`)
   for each known ATS host: `boards.greenhouse.io`, `job-boards.greenhouse.io`,
   `jobs.lever.co`, `jobs.ashbyhq.com`. It extracts the board token from each
   URL (first path segment, or `?for=` for Greenhouse embed links), skipping
   reserved words. Capped at `JOBPORTAL_DISCOVERY_LIMIT` URLs per host.
2. **Merge** - candidates = harvested tokens + every token already in
   `boards` (so this run re-verifies them too) + any `--add ats:token`.
3. **Verify** - `connector.verify()` does the cheapest call the ATS allows
   and returns a `BoardInfo` (company name, job count) or `None`.
4. **Upsert / age out** - a verified board is `upsert_board`ed as `active`
   with `discovered_via`. A previously-known token that now fails to verify
   gets a failure recorded (same path as a failed sweep) and eventually
   deactivates. A brand-new token that doesn't verify is simply dropped.

Measured hit rate on Common Crawl tokens in development: ~5 of 8 verify live.

### Adding more seed sources (Phase 2)

`candidate_tokens()` returns `{ats: {token}}`; anything producing that shape
plugs in next to Common Crawl in `run_discovery`. Planned: VC/accelerator
talent networks (Getro/Consider) which link straight to the underlying
Greenhouse/Lever/Ashby boards, and sitemap crawls for hand-added companies.

## Reliability (`http.py`)

Every connector and the crawler share one `HttpClient`. It owns, so no
connector has to:

- **Per-host rate limiting** - `JOBPORTAL_HOST_MIN_INTERVAL` seconds minimum
  between requests to the same host.
- **Retry** - exponential backoff + jitter on `429` / `5xx` / network errors,
  up to `JOBPORTAL_HTTP_RETRIES`, honoring `Retry-After`.
- **Conditional GET** - stores ETag / Last-Modified in `http_cache`; a `304`
  returns the cached body. Non-cacheable responses clear any stale entry.
- **Circuit breaker** - after `JOBPORTAL_CIRCUIT_THRESHOLD` consecutive
  failures a host is left alone for `JOBPORTAL_CIRCUIT_COOLDOWN` seconds;
  requests raise `CircuitOpen` without hitting the network. In-process, per
  run - one dead ATS can't stall the rest of a sweep.
- **Identifying User-Agent** - `job-portal/<version> (+mailto:<contact>)` from
  `JOBPORTAL_CONTACT`.

It uses its **own** SQLite connection so cache commits never interfere with a
sweep's posting transaction.

Politeness note: these are public endpoints and modest personal-use polling is
low-risk. Keep `JOBPORTAL_HOST_MIN_INTERVAL` >= 1s and don't republish scraped
descriptions.

## What gets kept: two clocks (`store.purge_stale`)

Nothing is ever scraped "from" a past date - every sweep reads what is on each
board **today**. What varies is how old those live listings are, and two
separate rules govern that. Conflating them is the easy mistake, so they are
kept explicitly apart.

**`JOBPORTAL_MAX_POSTING_AGE_DAYS` (default 90) - how old the role is.**
Measured on `posted_at`. A board still advertising something first published
years ago is showing an evergreen or abandoned req, not a live opening. Measured
on the real corpus, 35% of currently-listed postings were over 90 days old, and
the oldest were exactly what you would expect: a literal `testjobpost - Hr Head`,
an ACLU volunteer listing from 2019, a "2K Madrid General" pipeline req.
Enforced in two places - `sync` skips them at ingest so they never enter, and
`purge` clears any stored before the cap existed.

**`JOBPORTAL_RETENTION_DAYS` (default 7) - how long since we last saw it.**
Measured on `last_seen_at`. A posting the daily sync keeps finding is live and
never expires by this rule, no matter when it was published; one that fell off
its board is gone a week later.

A posting with no `posted_at` is never dropped by the age clock - unknown is not
the same as ancient. Either setting at `0` disables that clock.
`posting_revisions` cascade with their posting; `http_cache` ages out on the
retention clock.

### Why the ingest skip counts as "seen"

A posting skipped for age is still appended to the sweep's `seen` list before
being dropped. Without that, `close_missing` would find it absent and record a
closure that never happened, polluting the closure history. Counting it as seen
means it simply stops being refreshed and leaves through the retention window
instead.

## Dashboard (`web.py`)

`./manage.sh web` - FastAPI + Jinja, vanilla CSS/JS, no CDN so it works on a box
with no internet. Read-mostly: the only write path is the **Refresh live data**
button, which runs the same `run_sync` cron runs on a background thread behind a
non-blocking lock, reporting per-board progress. A second click while one is
running is a no-op, not a second sweep.

### Flockara redesign: landing, sign in, shared brand (2026-09-20)

The public landing page (`landing.html`) and the app's colours were rebuilt on
the shared Flockara kit, an identical block of `fk-` prefixed components that
also lives at the end of tailorbird-web's stylesheet (there is no shared
package, so change both copies together). The kit sits at the END of
`style.css` on purpose so its rules win ties, and its button and input
selectors are deliberately over specific (`html body .fk-btn.fk-btn`) because
this app's generic `button` and `input` rules would otherwise override them.

- **Dark only, one palette.** The interior tokens are now the kit palette (deep
  navy `#0A0F1C`, coral accent `#FF6F86`, violet, mint) and the old
  `prefers-color-scheme` light theme is gone. Anything filled with the accent
  (`.btn.primary`, `.nav-count`) uses `--on-accent` dark text, because white on
  coral fails contrast.
- **Brand.** `_brand.html` now holds a `mark()` macro (the inline flamingo SVG,
  single colour via `currentColor`) and `brand_row()` renders it, the product
  name, and a quiet "by Flockara" link that shows from 768px up. Signature
  unchanged, so every page picked it up. `favicon.svg` is the same mark on a
  navy tile with a coral to orange gradient; the PNG PWA icons were not touched.
- **Landing page.** Copy uses live `stats` values only. "Data freshness" comes
  from the newest sync run that passed health.py's full sweep test
  (`finished_at` set and `boards_total >= SYNC_FULL_SWEEP_MIN_BOARDS`), so a
  single board debug run cannot make the page claim the store is fresh; the
  `updated` filter in `web.py` renders it hour by hour and falls back to
  "Update time unavailable". The ranking is called smart matching, never AI,
  because it is local keyword scoring. The search preview is static HTML and CSS
  with fictional companies, labelled Example.
- **Sign in.** Same `POST /login`, field names and error handling. Adds real
  label associations, `aria-invalid` and a `role="alert"` message on failure, a
  Show/Hide password button that ships `hidden` and is enabled by JS, an
  `aria-busy` submit state that blocks a double submit (cleared on `pageshow`
  for the back forward cache), and no autofocus attribute: JS focuses the field
  only on a wide screen with hover, so a phone keyboard never opens over the
  page. That JS is its own block at the end of `app.js`, because the main block
  returns early on every page without the dashboard's filter form.
- **Result states.** Empty results, "No strong matches here", and search or
  export failures now use plain language with a Try again button; a raw
  exception string is never shown. Dashes were removed from the copy touched.

Verified in a real browser at 320, 360, 390, 768, 1024 and 1440 pixels: no
horizontal overflow, computed primary button style is the coral gradient with
dark text, the tab order reaches every control with a visible focus ring, the
toggle, busy state and error state work. Lighthouse mobile, local: 99 (baseline
live was 100), LCP 1.6s, CLS 0, TBT 0. Gzipped: style.css 11.7 KB, app.js 5.5 KB.

### Per-user pages (added 2026-09-04)

Three routes give each account its own data and its own admin surface,
mirroring tailorbird's account dashboard / admin accounts pages without
importing anything from that app:

- **`/downloads` - "My Downloads" (`downloads.py`)**, backed by a `downloads`
  table keyed on `(user_slug, posting_id)`. Deliberately **not** an application
  tracker - the account owner already tracks real application outcomes
  elsewhere - this only answers "have I already pulled this job into a ZIP",
  so re-running a search doesn't make you re-read jobs you already grabbed.
  Marked automatically by `/export` on every posting that made it into the
  file, and toggle-able by hand (`POST /downloads/toggle`) from a button on
  every job row and the detail drawer, for cases export doesn't cover. Private
  per user by construction: two accounts marking the same posting get two
  independent rows, cascade-deleted if the account or the posting goes away.
- **`/account` - self-service settings** (`accounts.update_profile`). Display
  name and email are self-service; a password change requires the *current*
  password (verified via `accounts.verify`, not just a valid session) so a
  stolen cookie alone can't lock the real owner out. Username stays
  admin-assigned.
- **`/admin/users` - manage accounts**, gated by `session.is_admin` via a
  `_require_admin` guard called at the top of each route (not middleware -
  unlike the session gate, there are only five routes that need it, so a
  per-route check reads more clearly than another allowlist). Wraps the same
  `accounts.py` primitives the CLI uses: create (password shown once in the
  page), reset password, promote/demote, delete. `accounts.set_admin` mirrors
  `delete`'s existing guard - refuses to demote the last remaining admin, the
  same way `delete` refuses to remove them - verified in isolation (two
  throwaway admin accounts, demoted one down to the last, confirmed both
  `set_admin` and `delete` refuse it, restored real state after).

`app.js` had to change shape for this: it used to assume `#filters`/`#results`/
`#export-btn` always exist, which crashed the whole script on any page that
doesn't have them. The dashboard-only wiring is now guarded behind
`if (!filters || !results || !exportBtn) return;`; the drawer and the download
toggle are wired at `document.body` so they work identically on the live
search results, the detail drawer, and the static list on `/downloads`.

### Mobile navigation (added 2026-09-06)

A real mobile-width QA pass (375/390/360px, not just a narrow desktop
window) found the primary nav completely unreachable on a phone:
`nav.nav-links` goes `display:none` below 860px with nothing replacing it,
so Jobs/My Downloads/Account/Help/Admin/Requests could only be reached by
typing a URL by hand.

First attempt was a `<details>`/`<summary>` disclosure - correct native
keyboard/screen-reader semantics for free, no JS. It broke the nav on
**desktop too**: a `<details>` element hides its non-`<summary>` content
whenever its `open` attribute is absent, and that turned out not to be an
ordinary, overridable author-stylesheet rule in the browser the page was
actually viewed in - `.nav-links{display:flex}` never got a chance to win,
confirmed by a real screenshot showing the nav missing at a width nowhere
near the mobile breakpoint. Replaced with a checkbox-driven toggle instead
(`_nav.html`: a visually-hidden `<input type="checkbox">`, a `<label for>`
that toggles it with a plain click, `.nav-links` shown via
`.nav-toggle-checkbox:checked ~ .nav-links`). `:checked ~` is basic,
universally-supported CSS with no native widget behavior to fight, unlike
`<details>`'s own hiding - the lesson being that a native-semantics
shortcut is only free when its default behavior is something you actually
want at every width the page needs to support.

The dropdown itself is `position: absolute; top: 100%` off `.topbar`, which
is already `position: sticky` - sticky, like relative/absolute/fixed,
establishes the containing block this anchors to, so the panel lands
directly under the header (however many rows it has wrapped to) rather than
under the document as a whole.

### "Job Portal | Flockara" line (`_brand.html`, added 2026-09-06)

The same QA pass found this line missing entirely on 5 of the app's 9 page
states - Account, My Downloads, Admin Users, Admin Requests, and Help's
signed-in view specifically (Help has two separate headers, signed-in and
signed-out, and only one had been fixed on a first pass) - while present on
the other 4. A real drift between pages of the same app that had nothing to
do with CSS: each page's header used to copy-paste this line by hand.
`_brand.html`'s `brand_row(version=None)` macro is now the only place it is
defined, included on all 9 states, so it cannot drift apart again the same
way. `version` is only passed on the Jobs dashboard, which is the one place
that ever showed it.

### Cramped admin tables (added 2026-09-06)

`/admin/users` and `/admin/requests` both hold a 6-column table (including
free-text notes) inside `.layout-single`'s 840px column - sized for reading
prose or filling out a short form, not for a data table an admin needs to
actually read before approving a real signup. `.layout-single.wide` (1180px)
is a variant for just these two pages; the form/help pages that are
genuinely better served by a narrower reading column keep the original
840px.

### Password visibility (`app.js`, added 2026-09-06)

Login and the account password-change form had no way to see what was
actually typed. `app.js` wraps every `type="password"` input on the page
with a "Show"/"Hide" toggle button at runtime rather than requiring each
template to opt in - dependency-free like the rest of the file, and any
future password field gets it automatically.

### Sign-on (`auth.py`, `accounts.py`)

`/` is a public intro page carrying live counts and the sign-in form; everything
else needs a session. Modelled on `tailorbird-web`'s flow, which is **read-only
reference** - nothing is imported from it and no file there was touched, because
job-portal's empty dependency graph is the point.

- **Password hashing** matches that app's scheme exactly: scrypt with
  `N=2**15, r=8, p=1`, a fresh 16-byte salt per account, base64 storage. A login
  for an account that does not exist still runs one scrypt against a fixed dummy
  salt, so "no such user" costs the same ~100ms as a real one - otherwise the
  1ms difference makes account enumeration trivially measurable.
- **The cookie carries identity, the database carries authority.** The signed
  payload is `{"slug": ..., "av": <auth_version>}`; `session_identity()`
  re-reads the row on every request, so deleting an account or revoking admin
  takes effect immediately rather than whenever the cookie happens to expire.
  `users.auth_version` is bumped on every password change/reset and the cookie's
  `av` is checked against it, so a reset drops every other session (a cookie
  from before this existed has no `av`, read as 0, matching a never-changed
  account). `/account/password` re-issues a fresh cookie for the current
  device so a self-service change signs out the *other* devices only.
- **No plaintext password ever goes into a URL, an email, or a log.** Admin
  create, request approval, and admin reset all create/lock the account with an
  unusable random credential and issue a **one-time set-password link**
  (`setup_tokens.py`: `secrets.token_urlsafe(32)`, only its SHA-256 stored,
  single-use via a conditional `used_at` UPDATE, `JOBPORTAL_SETUP_TOKEN_TTL_HOURS`
  default 48, a new link supersedes the user's prior unused one). The link is
  emailed if an address is on file and always shown once on the admin page. The
  public `GET/POST /set-password` route consumes it and the person picks their
  own password. This replaced putting `generate_password()`'s output (only ~17
  bits) in a `&new_password=` redirect param and a plaintext email. An admin
  reset also scrambles the stored credential immediately, so the old password
  and its sessions stop working before the link is used, not after.
- **The gate is middleware, not a per-route dependency.** `PUBLIC_PREFIXES` is
  a short allowlist; anything added later is protected by default instead of
  silently public because a decorator was forgotten.
- **`secure` is off by default** (`JOBPORTAL_COOKIE_SECURE`). tailorbird sets it
  because Funnel terminates TLS in front of it; this app is reached over plain
  `http://` on the tailnet, where a secure cookie would never be sent and login
  would fail with no visible error. Tailscale already encrypts that hop with
  WireGuard. Turn it on if you put an HTTPS proxy in front.
- Wrong password and unknown user return the **same** message - saying which
  would confirm whether an account exists.

Accounts are also managed from the CLI (`user add|list|passwd|delete`); there
the generated password is printed once to the operator's terminal, which is
not a URL/email/log, so that path is fine (its `generate_password()` gained a
hex tail to get off 17 bits regardless). The signing secret lives in
`.session_secret`, generated on first run, gitignored, and listed in
MIGRATION_SOP - losing it only logs everyone out.

**No session state.** The resume text rides in a hidden field posted with every
search. Nothing to store, expire, or migrate; restart the process mid-session
and the next click still works.

### Access control: two layers

Sign-on is the first layer; the bind address is still the second, and the one
that decides who can even reach the login page. `JOBPORTAL_WEB_HOST`:

- `127.0.0.1` - this machine only.
- `tailscale` - resolved at start-up via `tailscale ip -4` to this machine's
  tailnet address. Reachable from tailnet devices and nothing else; verified
  bound to the tailnet interface alone, with LAN and loopback refusing. Storing
  the literal IP instead would break the portability rule this project is built
  on - on a new server the same setting resolves to that server's address.
- `0.0.0.0` - every interface. Only behind an authenticating proxy.

`cmd_web` warns at start-up if no accounts exist yet, since nobody could sign
in. Two things to keep in mind on a tailnet: every device on it can reach the
login page, including ones belonging to *other accounts* (restrict with a
Tailscale ACL), and the port must not be one exposed via `tailscale funnel`,
which publishes to the open internet - there the sign-on would be the only
thing standing between the dashboard and the world.

**That last warning is exactly what happened, on purpose, 2026-09-05.**
This dashboard (rebranded "Job Portal" in its own templates for this) is
now reachable from the open internet at `https://jobs.flockara.com`, via a
Cloudflare Tunnel running on the same box (`/home/sundar/cloudflared`,
managed by the same conventions as the other apps - see
`/home/sundar/flockara-infra/CLAUDE.md` for the tunnel setup and the
security review done before
wiring it up: self-serve signup now exists (see "Self-serve signup" below,
added the same day the security review found its absence), gated behind
admin approval before any account is actually created, and password hashing
is the same scrypt scheme this file documents elsewhere - so the sign-on
page really is the only thing standing between this dashboard and the
world, exactly as warned above, and that tradeoff was made deliberately
rather than discovered by accident. `JOBPORTAL_WEB_HOST` was `tailscale`
when the tunnel was first wired up, so the ingress rule pointed at the
tailnet IP; it was changed to `127.0.0.1` the same day (2026-09-05) and the
ingress rule updated to `http://localhost:8811` to match, so that no
Cloudflare-facing route depends on Tailscale being present at all. The app
binds to loopback only, and the tunnel reaches it from THIS box.

### Self-serve signup, admin approval (added 2026-09-05)

Mirrors tailorbird-web's own account_requests flow: a public `GET`/`POST
/create-account` (added to `PUBLIC_PREFIXES`, no session needed) writes a
row to a new `account_requests` table, not directly into `users` - a
request never becomes a live account by itself. `job_portal/
account_requests.py` holds `create`/`get`/`list_pending`/`count_pending`/
`approve`/`reject`; `approve()` is the only path that calls
`accounts.create_pending()` (account with no usable password), then the
route issues a one-time set-password link the same way `/admin/users/create`
does (see "Sign-on" above). No plaintext is generated or emailed.

Admin review lives at `GET /admin/requests` (`admin_requests.html`, listed
in `_nav.html` next to the existing Admin link, both gated behind
`session.is_admin`), with `POST /admin/requests/{id}/approve` and
`.../reject`, both behind `_require_admin` like every other admin route.
`identifier_taken()` checks pending requests AND live users together, so a
second request for a username/email that's either already a real account
or already queued gets refused up front rather than queuing a request that
would fail at approval anyway.

**Email notifications now exist for the first time in this project** -
`job_portal/mailer.py`, a standalone copy of tailorbird-web's own
`app/mailer.py` shape (plain `smtplib`, text + HTML alternative), kept as
its own copy rather than an import because this project's dependency graph
is deliberately empty of tailorbird-web (the same reason `accounts.py`
re-implements the password hashing instead of importing it). Sends as
`job-portal@flockara.com` (`SMTP_FROM`, new `SMTP_*` vars in `.env`/
`config.py`) but authenticates as the real iCloud account
(`SMTP_USER=smtp-user@example.com`) - same iCloud Custom Email Domain
setup as tailorbird-web and resume-pipeline, see
`/home/sundar/flockara-infra/CLAUDE.md` for the DNS/SPF/DKIM/DMARC side of
this, which is shared across all three apps. Display name is `formataddr(("Job Portal -
Flockara", cfg.smtp_from))`, not a bare address. Emails: request received
(to the requester, at submission), a **one-time set-password link** (to the
requester, at approval, and again from an admin create/reset), and a plain
rejection notice (at rejection) - all best-effort (`mailer.is_configured()`
checked first, wrapped in `except Exception: pass`), since a failed
notification must never block the request/approval/rejection itself, same
reasoning as every `mailer.send()` call site in tailorbird-web. The link
also always renders once on the admin page, so email being down never
blocks onboarding.

Verified end to end (originally with generated passwords; re-verified after
the set-password-link change, 2026-09-10) with throwaway accounts and a real
request row: submitted, listed on `/admin/requests`, approved (account
created with no usable password, a single-use setup link issued and shown,
request marked `approved` with `reviewed_by` set), the link followed to
choose a password, that password used to sign in; a second request rejected;
an admin reset confirmed to invalidate the old password and every existing
session for that account. Cleaned up after (`users`, `account_requests`,
`setup_tokens`).

**Sent mail now shows up in Sent (added 2026-09-05)**: iCloud's SMTP does
NOT automatically file a raw `smtplib` send into "Sent Messages" the way
Gmail does - verified directly via IMAP (a real send didn't move the
folder's message count). `_append_to_sent()` replicates what a real mail
client does (an explicit IMAP APPEND right after sending), called from
`send()` itself, best-effort so a transient IMAP hiccup never makes an
already-delivered email look like it failed. Own copy of the identical fix
in tailorbird-web's `app/mailer.py` - see
`/home/sundar/flockara-infra/CLAUDE.md` for the real bug hit while building it (`imaplib.append()` needs the mailbox
name quoted itself, unlike `select()` - the unquoted form silently failed
every append until caught with a real before/after IMAP count check).

### Refresh is admin-only (fixed 2026-09-05)

`POST /refresh` and `GET /refresh/status` had no admin check at all -
`refresh.start()` runs a full board sweep across every connector, the same
resource-intensive operation the daily cron job runs, and any signed-in
account (not just the admin who provisioned it) could trigger it, with the
button rendered unconditionally in `dashboard.html` for every user. Both
routes now call the same `_require_admin` every `/admin/*` route already
used, and the button plus the `#refresh-panel` container are wrapped in
`{% if session.is_admin %}` in the template - the container itself has to
be gone too, not just the button, since `app.js`'s `pollRefresh()` runs
unconditionally on page load whenever `#refresh-panel` exists in the DOM;
leaving an empty container behind would have shown a raw "Admins only."
403 body inside it for every regular user on every page load. Verified
with a real throwaway regular (non-admin) account: the dashboard HTML has
no `refresh-btn`/`refresh-panel` markup and no Admin/Requests nav links,
and direct requests to `/refresh`, `/refresh/status`, `/admin/requests`,
`/admin/users` all return 403 - re-verified an admin account still gets
200 on all of the above.

### Help page, deliberately no chatbot (added 2026-09-05)

Tailorbird-web has a full LLM-free FAQ chatbot (`app/faq_bot.py`, see
`/home/sundar/tailorbird-web/docs/chatbot.md`) that also now answers Job
Portal questions since it
renders on the shared Flockara homepage. This project doesn't get its own
copy - a plain static `GET /help` page (`help.html`) covers the same real
ground (what the app does, getting an account, resume scoring and
privacy, search/filters, downloads, data freshness, contact) with no
matching logic, no knowledge base to keep in sync, nothing to maintain
beyond the page's own text. In `PUBLIC_PREFIXES`, so it's reachable
pre-login from the landing page's footer and post-login from `_nav.html`
(both link to the same page; the route reads the session itself, same
pattern as `index()`, purely to decide which header to render).

### Fit scoring (`search.score_against_resume`)

TF-IDF term coverage between the resume and each job (`_job_coverage()`),
computed locally: free, instant, deterministic, no API key, no network call.
It ranks a shortlist - the judgement-heavy scoring of one CV against one JD
is a different job and belongs to whatever tool actually tailors the CV.

Details that matter:

- **Coverage of the job's full weighted vocabulary, normalized by the job's
  vector alone - not symmetric cosine (fixed 2026-09-07).** An earlier,
  different "term coverage" attempt scored "share of the job's *top-IDF*
  terms the resume covers" and returned ~0 for everything, because ranking a
  job's terms by IDF and keeping only the rarest selects one-off phrases and
  company names a resume can never match - that failure is why the code
  switched to plain symmetric cosine (dot / (norm(resume) * norm(job))) in
  the first place. Symmetric cosine has a different, subtler problem:
  dividing by the RESUME's own norm too means a long, wide-ranging resume
  scores *lower* against the exact same job than a short one containing only
  the relevant terms, purely because the long resume's vector is bigger -
  confirmed directly: identical relevant content, with a pile of unrelated
  content appended to simulate a 13-page multi-domain resume, more than
  halved the score in one isolated test (0.40 -> 0.19) despite covering the
  job exactly as well. A user with a genuinely long, wide-ranging resume
  reported far fewer strong matches than expected, and a second report -
  the same resume trimmed down produced visibly more matches - pinned it
  down precisely. `_job_coverage()` keeps the FULL weighted dot product
  (every shared term, not just the job's rarest ones - avoiding the first
  failure) but normalizes only by the job's own vector - avoiding the
  second: a 13-page resume that truly covers a job's needs now scores the
  same as a 1-page resume covering the identical needs, confirmed with the
  same isolated test (0.3179 for both, exactly, once resume length is the
  only thing that differs).
- **Bigrams alongside unigrams** - "machine learning" carries meaning its two
  words do not - and title terms counted 3x, since the title is the strongest
  statement of what a role is.
- **Terms seen in only one posting are dropped** from the vocabulary; they are
  typos, names and one-offs, and only add noise.
- **Scores are relative to the result set** (best match = 100), and labelled that
  way. Absolute thresholds do not transfer: re-measured against this corpus
  after the formula fix above, a real posting used as its own "resume" (the
  best case possible) scores about 0.49 raw; an ordinary good match scores
  roughly 0.03-0.05; pure random noise scores about 0.01-0.013 - a
  meaningfully different scale than symmetric cosine's old ~0.09-0.11 /
  ~0.003, which is why `LOW_CONFIDENCE_SIMILARITY` moved from 0.045 to 0.02
  in the same change (0.045 would now flag most genuinely good matches as
  low-confidence). The ceiling still moves with how rare the resume's
  vocabulary is - a nursing CV out-scores an engineering one purely because
  there are fewer nursing posts to dilute its terms. When even the top raw
  similarity is below `LOW_CONFIDENCE_SIMILARITY` the page says so rather
  than dressing a poor set up as a 100.
- **The scoring pool is decoupled from "Max results" (2026-09-07).** It used
  to just score whatever `search()` returned for the dashboard's own
  filters, capped at `f.limit` (100-1000, the "Max results" dropdown). With
  no keyword query, "relevance" sort degrades to newest-first (see SORTS),
  so a broad resume search - no keywords, just "show me what fits" - only
  ever compared against the ~600 (the old `SCORE_CANDIDATE_CAP`) newest
  postings in a ~72K-posting store: under 1%, and a recency-biased 1% at
  that. A user with a long, wide-ranging resume reasonably expected far more
  than a handful of strong matches out of the whole store and got very few,
  because the whole store was never actually searched.
  `search(conn, f, limit=RESUME_SCORE_POOL_LIMIT)` now fetches a much wider
  8,000-posting pool specifically for scoring, independent of what
  `f.limit` will ultimately display; `score_against_resume()`'s own
  `SCORE_CANDIDATE_CAP` was raised to match, since raising one without the
  other would just re-truncate at the second cap. 8,000 was picked from a
  real timing run against this store (~7s end to end at that size, ~34s to
  score literally everything) - a deliberate latency-for-completeness
  trade, not free. `filters.limit` (Max results) still governs what's
  actually shown, applied by slicing the now similarity-sorted list down to
  size *after* scoring, so what's displayed is the truly best-fitting N,
  not the first N in SQL order.

Sanity-checked against the live corpus: an engineering CV ranks platform and
backend roles first (matching on grpc, kubernetes, terraform, kafka); an
unrelated nursing CV ranks *Nurse Care Coordinator* first, then veterinary roles.

- **Negation in resume text was scored as positive evidence (fixed
  2026-09-11, found by a live QA audit).** `tokenize()`/`term_counts()` have
  no concept of polarity - a resume stating "No experience in finance"
  dropped "no" and "experience" as stopwords while "finance" survived
  untouched and scored exactly like real finance experience. Reproduced
  directly against the live corpus: a Python/Django backend resume that
  explicitly listed no experience in sales, nursing, retail, mechanical
  engineering, recruiting, or finance still ranked an *Area Finance Manager*
  posting at 84 (matched on "finance") and a *Senior Mechanical Engineer* at
  40.

  `strip_negated_terms()` runs on resume text only (never job text - "no
  experience required" in a JD has different semantics) before
  `term_counts()`, per clause (split on `.!?;` and newlines, so "No Java.
  Python for 8 years." only negates Java). Two cue tiers: **enumeration**
  cues ("no experience in", "not experienced in", "never worked in",
  "without experience in") drop to the end of the clause, since that is the
  idiom resumes use to list several excluded domains across commas and
  "or" in one go; **single-target** cues ("not a/an", "avoid", "exclude",
  and a bare "no"/"not" with none of the enumeration words following) only
  drop up to the next comma, so an incidental "not" or "avoid" earlier in a
  longer clause doesn't swallow real positive evidence that comes after it
  ("not sure about relocation, but 5 years in backend development" keeps
  "backend development"). `never`/`without` only trigger when followed by
  one of a small set of verbs (worked/had/used/touched/done /
  experience/background) - an ordinary achievement bullet ("Never missed a
  deadline...", "delivered without a single rollback") is not mistaken for
  a stated exclusion.

  Deliberately narrow - a full negation-scope parser is a much larger NLP
  problem - and scoped to the explicit self-declared-exclusion phrasing the
  reported failures actually used, not every way negation can appear in
  English. `job_portal/tests/test_search.py` (new) covers all of the
  report's own required cases plus the false-positive guards above.
  Re-verified against the live corpus with the fix applied: the exact
  *Area Finance Manager* posting from the report now scores 0 with no
  matched terms (previously 84); finance/sales/mechanical/nursing/retail/
  recruiting titles that used to appear in the top 20-60 for this resume
  now rank past 200 at scores of 5-10, matching only on generic residual
  terms.

- **Generic tokens and double-counted bigrams inflated scores (fixed
  2026-09-11, same audit).** Matched-term explanations showed words like
  "seeking", "preferably", "roles", "services", "building", "states",
  "united", "engineer" - none of which say anything about fit in a store
  this heavily skewed toward engineering roles - as if they were real
  shared skills. Separately, `term_counts()` counted an adjacent bigram
  ("docker kubernetes") at full weight ALONGSIDE both of its full-weight
  component unigrams ("docker", "kubernetes"), so one adjacent mention
  contributed three positive dimensions to the same TF-IDF vector instead
  of one, inflating `_job_coverage()`'s dot product whenever two shared
  skills happened to sit next to each other and showing all three as
  separate "matched" terms in the explanation.

  `STOPWORDS` gained the words above (`services`/`building`/`states`/
  `united`/`engineer`/`engineers`/`engineering`/`seeking`/`preferably`/
  `roles`). `term_counts()`'s bigram contribution is now halved
  (`_BIGRAM_WEIGHT = 0.5`) rather than counted at the same weight as its
  unigrams - keeps the real intent (a phrase like "machine learning" means
  more than its two words apart) without one adjacent pair outweighing two
  unrelated skills mentioned elsewhere. `matched`/`missing` now go through
  `_dedupe_overlapping_terms()`, which claims each shared word for
  whichever form (a bigram or its unigrams) sorts higher and skips anything
  else that would reuse an already-claimed word - so the ten-item
  explanation list never shows the same underlying evidence three times.

  The same widened-stoplist idea applies to Fit Check's own two separate
  word lists (`matching/textutil.py`'s `STOPWORDS`, `matching/
  assessment.py`'s `_GENERIC`) - see that module's README for the
  Fit-Check-side version of this fix (`where`/`one`/`first`/`other`/`use`/
  `own`/`building`/`record`/`processing`/`states`/`united` established
  requirements they had nothing to do with).

  `job_portal/tests/test_search.py` gained `GenericTokenStoplist` and
  `BigramDoubleCounting` test classes. Re-verified against the live
  corpus: the top 20 results for the same audit resume now show clean,
  meaningful `matched` lists (`['postgresql', 'backend', 'kubernetes',
  'aws', 'python']`, no redundant word pairs, no filler), while the
  negation fix's demotion of finance/sales/mechanical/nursing/retail/
  recruiting titles is unaffected.

- **The selected sort was silently discarded once a resume was loaded
  (fixed 2026-09-11, same audit).** `search()` fetches the scoring pool in
  whatever order `filters.sort` asks for (see `SORTS`), but
  `score_against_resume()` always finished with a flat
  `sort(key=similarity, reverse=True)` regardless - so picking "Newest
  first" showed ages like 3d, 12d, 16d, ... and "Highest pay" put a $220K
  result above $304K/$370K/$445K ones, both silently reordered into pure
  fit order. Reproduced directly against the live corpus before the fix.

  `score_against_resume()` now takes a `sort` argument and
  `_resort_scored()` orders the final list the way each mode actually
  promises, using fit similarity only as the tie-break: `newest`/`oldest`
  by `COALESCE(posted_at, first_seen_at)`, `salary` by `comp_max`
  descending (NULLs last), `company` by company then title, matching
  `SORTS`' own SQL ordering field-for-field so the pool's fetch order and
  the final display order can never disagree. `relevance` is unchanged -
  fit descending IS the promised order there. `web.py`'s call site passes
  `filters.sort` through; the results template's summary line
  (`_SORT_SUMMARY` in `web.py`) now says "sorted by newest first" /
  "highest pay" / "company" with the fit score noted as reference, instead
  of unconditionally claiming "ranked by resume fit" the way the old,
  sort-ignoring code did for every mode.

  `job_portal/tests/test_search.py`'s `SortHonored` class (new) builds a
  real temp SQLite database with three postings sharing identical
  description text (so similarity ties across the board, isolating the
  sort key itself - a fit-order regression can't accidentally pass by
  coincidence) and asserts the exact expected id order for all five sorts;
  confirmed to fail (`TypeError: unexpected keyword argument 'sort'`)
  against the pre-fix code. Re-verified against the live corpus: "Newest
  first" and "Highest pay" both now show strictly-ordered dates/salaries
  with a resume loaded, and "relevance" is unchanged (monotonically
  non-increasing scores).

- **Duplicate location/requisition postings dominated results (fixed
  2026-09-11, same audit).** `search()` had no clustering at all - every
  ATS requisition/location record was a first-class separate row, and
  `postings` is keyed by `(source_ats, board_token, external_id)`, which
  treats each one as genuinely distinct. With remote + senior filters, 115
  of the first 200 real results were duplicate title+company pairs, and
  one Bluelight Consulting title alone occupied 101 rows for different
  city-specific posting ids.

  `models.JobPosting.dedupe_fingerprint()` (new) hashes normalized
  company + title + employment_type + source_ats + a hash of the full
  description text - deliberately excluding `locations`, `apply_url` and
  `canonical_url` (which `content_hash()` includes, and which genuinely
  differ per location variant by design), so one role cross-posted to 100
  cities collapses to one fingerprint while a company's genuinely
  different open roles stay separate even when they happen to share a
  title. Computed in `store.py`'s `upsert_posting` for every new/changed
  posting; `backfill_dedupe_fingerprints.py` (new, same shape as
  `backfill_countries.py`) computed it for the ~83,600 pre-existing rows
  in ~19s.

  `search()` now dedupes in SQL, before ranking and before the result
  limit (not after): a `WITH ranked AS (...)` CTE adds `ROW_NUMBER() OVER
  (PARTITION BY dedupe_fingerprint ORDER BY posted date DESC, id ASC)` to
  pick one representative per group (the newest, ID as a final
  deterministic tiebreak) and `COUNT(*) OVER` the same partition as
  `dupe_count`, then the outer query keeps only `dupe_rn = 1` and applies
  the normal `ORDER BY`/`LIMIT` on top - so every sort mode (relevance,
  newest, oldest, salary, company) dedupes identically.
  `COALESCE(dedupe_fingerprint, 'id-' || id)` guards the vanishingly
  unlikely case of a NULL fingerprint from clustering unrelated rows
  together the way a literal NULL would in a plain `PARTITION BY`.
  `search_count()` now counts `DISTINCT` fingerprint groups too, so "Found
  N jobs" reflects the same deduped number `search()` actually returns
  from. `dashboard.html`'s result row shows a plain "+N other locations"
  note when `dupe_count > 1` (no interactive expand-to-see-all-variants
  control - a deliberate scope decision, not the report's exact "101
  locations" clickable UI, since building a second endpoint plus expand
  interaction was a materially bigger lift than the dedup fix itself; the
  representative's own apply link still works, it just isn't every
  variant's own link). A per-company/per-title diversification cap for
  genuinely separate requisitions (the report's other suggestion) was
  also left out: the report's own concrete numbers are fully explained by
  literal duplicate rows, not by legitimately-different postings crowding
  a page, so fingerprint dedup alone addresses the measured defect.

  New `Deduplication` test class (5 tests, real temp SQLite database via
  `JobPosting`/`upsert_posting`) reproduces the exact report scenario (one
  role, 101 cities, one search result), confirms a genuinely different
  role from the same company stays separate, confirms the representative
  is the newest of the group, confirms `dupe_count` is 1 for a unique
  posting, and confirms dedup holds under all five sort modes - all five
  confirmed to fail against the pre-fix code. Live: backfilled all 83,619
  existing rows (0 NULL fingerprints afterward); 75,191 open postings
  collapsed to 67,644 distinct fingerprint groups; the exact
  Bluelightconsulting company from the report now shows five separate
  101-count groups (one per genuinely distinct role) instead of one
  undifferentiated mass; re-running the report's own remote+senior
  reproduction found the duplicate rate in the first 200 results dropped
  from the reported 57.5% to 6.0% (the remainder are postings that
  legitimately share a title+company but differ in content, which is
  correct - the fingerprint includes a full description hash, not just
  the title). Dashboard restarted, local + public URL both 200.

- **A near-empty job description could hijack the entire 0-100 scale
  (fixed 2026-09-17, live user report).** A posting with almost no
  description text - a failed detail-fetch stored as the literal string
  `"UNAVAILABLE"` (12 of these on `icims` alone), or any other near-empty
  one - has a tiny job vector, and `_job_coverage()` normalizes only by
  the JOB's own vector norm (deliberately, so long resumes aren't
  penalized - see the entry above). Even one coincidental word overlap
  with the resume then produces a similarity inflated by that tiny
  denominator. Confirmed directly: a "Field Intern" posting whose entire
  description was `"UNAVAILABLE"` scored **100** (the best match in its
  set) at raw similarity 0.350 - higher than a genuinely strong,
  well-described Senior Backend Engineer match at 0.262. Because every
  score is shown *relative to the best match in the set*, that one
  outlier compressed every other posting's displayed score - in one real
  user's filtered search (country=USA, posted-within-7-days), this
  silently kept 13 genuinely good matches (which should have read 73-100)
  below their own stated 70+ quality threshold: only 5 were visible
  instead of 18.

  `MIN_DESCRIPTION_CHARS_FOR_SCORING` (50) now excludes any posting whose
  description is shorter than that from scoring entirely - it never gets
  a `job_vec`, so it can never become `best` and never displays a fake
  score (falls into the same `score=0, band="weak"` path a posting with
  literally no shared terms already used). This is the same "insufficient
  evidence, don't invent a verdict" principle `matching/assessment.py`
  already applies per-requirement, applied here to the whole scorer.
  `ThinDescriptionExcluded` in `job_portal/tests/test_search.py` (3 new
  tests) covers it; confirmed to fail against the pre-fix code. Live,
  same real resume and filter: 70+ matches went from 5 to 18, "Field
  Intern" disappeared from the results entirely, and the top match
  correctly became a genuine "AI Engineer" role at a real 100.

- **`posted_at` mixes at least three timestamp formats, and every date
  comparison treated it as a plain string (fixed 2026-09-19, proactive
  audit).** Different source ATSes write `posted_at` differently - a
  `'Z'`-suffixed UTC timestamp (~60% of live rows), a bare date with no
  time component (~12%), or an explicit non-UTC offset like `-04:00`
  (~18% between those two and other variants) - and `store.py` never
  normalized any of it on the way in. SQLite compares `TEXT` columns
  lexicographically, and Python's own `sort()` does the same on raw
  strings, so every place that ordered or filtered by date was comparing
  strings that don't track real chronological order across formats. The
  clearest failure: a posting timestamped `2026-08-31T23:49:51-04:00` is
  the same instant as `2026-09-01T03:49:51Z`, genuinely a September
  posting, but its string starts with `2026-08-31`, so a raw comparison
  ranked it as August - "Newest first" put real September postings using
  a `-04:00` offset *behind* older same-day `Z` postings, and a bare
  `2026-09-18` date sorted as older or newer than a same-day full
  timestamp purely because it's a shorter string, never because of the
  actual time of day. This affected three separate SQL sites, not just
  display order: the `SORTS` mapping (`search()`'s `ORDER BY` and
  `_resort_scored()`'s Python-level re-sort), the `posted_within_days`
  filter's cutoff comparison (could silently drop a qualifying posting
  whose offset crossed the day boundary), and the dedup `ROW_NUMBER()`
  in `search()` that picks which row represents a duplicate-location
  group as "the newest" - all three used the identical raw
  `COALESCE(posted_at, first_seen_at)` comparison.

  Fixed at the root: every one of those three SQL sites now wraps the
  comparison in SQLite's `julianday()` (this server runs SQLite 3.46.1;
  `julianday()` has parsed a trailing UTC offset correctly since 3.42.0),
  which parses all of SQLite's recognized time-value formats - `Z`, an
  explicit offset, or a bare date defaulting to midnight - into one
  comparable real number. `_sort_date_key()` (the Python-level tie-break
  key `_resort_scored()` uses) now parses with `datetime.fromisoformat()`
  and normalizes to a UTC-aware `datetime` instead of returning the raw
  string, so the SQL pool order and the final Python-level order can
  never disagree about what "newest" means, the same "must match
  field-for-field" invariant the sort-order fix above already
  established. A missing or unparseable value still sorts as the
  earliest possible instant, matching the old empty-string sentinel's
  behavior for ascending order.

  `job_portal/tests/test_search.py`'s new `DateSortTimestampFormats`
  class (6 tests) builds three postings whose strings and true
  chronological order disagree in exactly this way and asserts both the
  Python-level (`_ids` via `score_against_resume(..., sort=...)`) and
  SQL-level (`search()` directly, and `_build_clauses()`'s emitted
  clause text) orderings are instant-correct; all 6 confirmed to fail
  against the pre-fix code (`git stash` on just `search.py`). Full suite
  (101 tests across `job_portal/tests` and `job_portal/matching/tests`)
  still green after the fix. Live: re-ran "newest first" against the
  real corpus and walked every returned row's true UTC instant to
  confirm strictly-descending order (it was), then specifically pulled
  real `-04:00`-offset rows from late August and confirmed
  `julianday()` correctly places them after the September 1st UTC
  boundary they actually cross.

- **The dashboard header, by-ATS/by-workplace/with-salary facets, and the
  country dropdown all counted raw rows, not deduped jobs (fixed
  2026-09-19, same proactive audit).** `search()` and `search_count()`
  were fixed on 2026-09-11 to collapse location/requisition variants of
  one role onto a single `dedupe_fingerprint` before ranking, but
  `facet_counts()` and `country_options()` - built independently, for a
  different part of the page - never got the same treatment; both still
  ran a plain `COUNT(*)`/`GROUP BY` over raw `postings` rows. A role
  cross-posted to 100 cities is 100 rows sharing one fingerprint, so the
  dashboard's "N open jobs" header, the by-ATS and by-workplace
  breakdowns, and the with-salary count were all inflated by however much
  duplicate-location padding the store happened to have - measured at
  **12.06%** on a real snapshot (75,202 raw open rows vs 67,106 actual
  distinct jobs). The country dropdown had it worse, since one heavily
  cross-posted country absorbs every city variant of every role
  headquartered there: Germany's count alone was off by **+1,059** (4,650
  raw vs 3,591 actual) on the same snapshot.

  Both functions now build on the identical representative-row selection
  search() uses (`ROW_NUMBER() OVER (PARTITION BY
  COALESCE(dedupe_fingerprint, 'id-' || id) ORDER BY
  julianday(COALESCE(posted_at, first_seen_at)) DESC, id ASC) = 1`), so a
  fingerprint group's newest row is the one and only row that gets
  counted anywhere - the same job a person actually sees after `search()`
  dedupes it. `facet_counts()` pulls that representative set once and
  aggregates `open`/`companies`/`by_ats`/`with_salary`/`by_workplace` from
  it in Python with `Counter`, rather than five separate raw SQL
  aggregates; `country_options()` keeps its `json_each` unnesting in SQL
  but scopes it to the same representative subquery, so a job cross-posted
  to many same-country cities still counts once for that country, while a
  job genuinely posted in two different countries still counts once for
  each (verified explicitly - dedup only collapses location/requisition
  variants of the *same* fingerprint, never two genuinely different
  roles). `companies` was already correct before this fix
  (`COUNT(DISTINCT company_name)` already collapsed a company's own
  location variants on its own) and is unchanged in effect, just now
  computed from the same materialized representative set for consistency.

  New `FacetCountsDeduplicated` test class in
  `job_portal/tests/test_search.py` (4 tests, real temp SQLite database
  via `JobPosting`/`upsert_posting`, same fixture style as
  `Deduplication`): one role cross-posted to 3 US cities plus one
  genuinely separate Germany role confirms `facet_counts()["open"]` is 2
  (not 4), confirms `by_ats`/`with_salary` dedupe the same way, confirms
  `country_options()` shows United States: 1 and Germany: 1 (not 3 and
  1), and confirms two genuinely different same-country roles still count
  as 2 - the last one passes both before and after the fix, proving the
  fix doesn't over-collapse. The other 3 confirmed to fail against the
  pre-fix code (`git stash` on just `search.py`). Full suite (105 tests)
  green after the fix. Live, against the real store: `open` dropped from
  75,202 to 67,106, `with_salary` from 3,906 to 3,762, and United
  States/Germany from 27,944/4,650 to 25,051/3,591 - all matching the
  measured discrepancies exactly.

- **A short-but-real posting could still hijack the top of the scale
  through one or two coincidental word matches (fixed 2026-09-19, same
  audit, closing the gap the thin-description fix above explicitly left
  open).** That earlier fix only excludes near-empty placeholder text
  under `MIN_DESCRIPTION_CHARS_FOR_SCORING`. A posting can clear 50
  characters by a wide margin and still let one or two words carry the
  whole score: confirmed directly against a real backend/ML resume, a real
  377-character "Delivery Driver" posting scored 70/100 "strong" - a
  top-15 result ahead of several genuine DevOps/AI matches - entirely on
  generic English words ("driver"/"table"/"orders") that mean something
  else in tech vocabulary, and a real 193-character non-English posting
  whose only tokenizable content was "Additional Information" scored a
  perfect 100, the single best match in its whole result set, from
  sharing just the word "information".

  A first attempt gated `_job_coverage()` on the job's total TF-IDF-weighted
  vocabulary mass (`job_norm_sq`, the ratio's denominator) below an
  absolute floor calibrated against a 4,000-posting sample of this corpus.
  That broke real narrow searches: idf is computed over whatever candidate
  pool `score_against_resume()` is actually scoring, so a specific keyword
  search that returns only a handful of results mechanically shrinks every
  job's `job_norm_sq` in it, genuine postings included. Confirmed directly
  before shipping it: a real 5-result search for "rust distributed
  database raft consensus" scored "Senior Distributed Systems Engineer"
  (`job_norm_sq` 942) as 0 under that version, when it was a real 46/100
  "fair" match before it and should have stayed one - caught by re-running
  the exact same live-search checks this fix's predecessor used, not by a
  unit test (the failure only shows up against the real corpus's idf
  scale, not a synthetic one).

  What actually separates the two confirmed false positives from every
  genuine match checked, in both large and small real pools, is not
  vocabulary size but **shared-term concentration**: what fraction of the
  total matched weight rides on the single heaviest shared term. A
  coincidental match rides on one or two words - "information" is
  literally 100% one term, "Delivery Driver" is 31% on "driver" alone.
  A genuine match spreads across dozens-to-hundreds of shared terms, none
  dominant, regardless of whether the pool is 5 postings or 4,000 - every
  legitimate match sampled measured under 10% top-term share with 50+
  shared terms, every confirmed false positive measured 24% or higher
  with 10 or fewer. This ratio needs no knowledge of the pool's size or
  the corpus's overall scale, which is exactly why it survives the
  narrow-search case the first attempt did not - re-verified against the
  same two small real searches that broke the first version, both
  unaffected by the second.

  `_job_coverage()` now rejects a match whose top shared term exceeds
  `MAX_SINGLE_TERM_MATCH_SHARE` (0.2) of the total shared weight, the same
  "insufficient evidence" early-return the near-empty-description check
  already uses. New `ConcentratedMatchExcluded` test class in
  `job_portal/tests/test_search.py` (2 tests, pure function, no database)
  asserts a hand-built one-dominant-term match scores 0 and a hand-built
  broad-based match scores normally; confirmed to fail against the pre-fix
  code (`git stash` on just `search.py` produces an `ImportError` since the
  new constant does not exist yet). Fixing this exposed that
  `ThinDescriptionExcluded`'s own fixture (three single-sentence postings,
  the previous fix's test) was itself too sparse to fairly judge a
  concentration ratio - a two-real-document idf universe cannot tell a
  genuinely common word like "backend" apart from a rare one, since
  MIN_DOC_FREQUENCY needs a term to appear in 2+ documents to get any idf
  weight at all and there are only 2 to choose from. Enriched that
  fixture's resume and job text to a more realistic length (still short,
  but spreading the same skills across several sentences the way an
  actual posting or resume does) so it no longer trips the same artifact.

  Live, against the real store: the "Delivery Driver" and non-English
  postings both dropped to `score=0, band=weak`; a top-15 re-run of the
  original 330-posting mixed pool (30 postings sized 310-454 characters
  plus 300 normal ones) no longer has a single short posting anywhere in
  the top 15, and 28 of the 29 previously-short-and-scoring postings in
  that pool now score 0. The one exception - "Pizza Maker/Cashier" at
  55/100 "fair" on generic words like "prep"/"orders"/"items", none of
  them individually dominant - is a genuine, if narrower, limitation of
  this fix: broad-but-coincidental overlap across many equally-weighted
  generic terms isn't concentration on one term, so it isn't caught by
  this check. It stayed at "fair," never reached "strong" or the top 15,
  and never crossed the 70+ threshold the live user report was specifically
  about, so this is scoped as a known remaining gap rather than something
  this fix claims to close completely.

- **Follow up to the facet dedup (2026-09-20): it made every page view about
  half a second slower, so web.py now caches it.** Deduplicating
  `facet_counts()` and `country_options()` with a window function over ~75K
  postings costs about 0.5s per call (measured with a plain timer after the
  fact; it should have been measured in the same change). Both run on every
  dashboard load, and the redesigned landing page now shows the deduplicated
  open roles and company counts too, so `web.py` holds both results for ten
  minutes (`_cached_facets`, `_cached_countries`). The data only changes when
  the daily sync or purge runs, so a ten minute delay is invisible; the first
  request after each expiry pays the 0.5s, every other one about 2ms.
  The landing page's "Open roles" moved from a raw row count (75,202) to the
  deduplicated one (67,106) so it matches the dashboard header.

- **Landing follow ups after a design review (2026-09-20).** The header mark is
  now a leaning F in a coral tile (see tailorbird-web `docs/ui.md`), Contact links to
  `https://flockara.com/contact` (a real form; `mailto:` did nothing without a mail
  app) and Privacy and Terms to `https://flockara.com/privacy` and `/terms`. The
  privacy line now reads "Matching runs on Flockara's private server. Your resume
  is not sent to third party AI services." because "this machine" could be read as
  the visitor's own device. `content-visibility` and the opacity based entrance
  animation were removed from the kit copy (the kit is duplicated between the two
  repos, change both). `/robots.txt` is public so crawlers do not get a redirect
  to the sign in page.

### Advanced filters

All applied in SQL so the result set is small before any text is touched:
keywords (ANDed, optionally title-only), words to **exclude**, **location**,
**country**, company, companies to exclude, workplace type, **seniority**,
department/team, employment type, posting age, minimum salary, and sort order.

Four are worth explaining:

- **Seniority is read from the title, not the description** - a description
  saying "reports to the Director" tells you nothing about the level of the
  role being advertised. `SENIORITY_PATTERNS` holds the per-band title
  substrings; "mid" is the one band with no patterns of its own, defined as
  *none of the other bands matched*, because no title says "mid-level engineer".
- **Exclusions COALESCE before comparing.** `NOT LIKE` against a NULL column is
  NULL, not true, so a posting with no description would silently drop out of
  every excluding search.
- **Location is multi-select free text, not a dropdown.** `Filters.location`
  is a `list[str]`; `_build_clauses()` in `search.py` ORs a `locations LIKE
  '%...%'` per value, so picking Berlin and Remote widens the results
  instead of requiring a posting that names both. On the dashboard this is
  chips (`app.js`), not a `<select multiple>` - each pick becomes its own
  hidden `name="location"` input, collected by `FormData` the same way the
  ats/workplace checkboxes already are, and free-typed text neither in the
  list nor picked from it still becomes a chip on Enter. Suggestions come
  from `location_options()`, the ~400 most common actual `locations` entries
  (via SQLite's `json_each`, since each posting's `locations` is a JSON
  array) rendered into a `<datalist>` that JS reads as pure data - not wired
  via the input's own `list=` attribute, since the browser's native
  `<datalist>` popup is unstyled and on at least one real browser rendered
  as a jarring light panel on an otherwise dark page. A short-lived separate
  Country box (added 2026-09-06, the same `locations LIKE '%...%'` clause as
  Location, just ANDed with it) was merged into this field first, on
  2026-09-07 - two free-text boxes over the same unstructured column mainly
  bought a second way to mistype your way to zero results.
- **Country is a real dropdown, not free text (`geo.py`, added 2026-09-07,
  same day as the merge above).** No ATS's public API gives a genuine,
  separate country field per posting - not even Workday's; its raw API has
  one, but the connector never captures it (see connectors/workday.py) - so
  `postings.countries` (JSON array, like `locations`) is inferred from each
  posting's own `locations` text by a small local rule-based parser, no
  external geocoding service or new dependency, the same kind of fix as
  `looks_remote()` in `connectors/base.py`. It resolves about 85% of open
  postings to at least one of 75 distinct countries, favoring a missing
  answer over a wrong one wherever a location string is ambiguous (bare
  "Georgia" reads as the US state, not the country, since this store is
  overwhelmingly US/western-tech postings and the state is far more common
  here - see the comment in `geo.py` for the reasoning). `country_options()`
  gives the dashboard's `<select>` its alphabetical, real-counts list - the
  "beautiful sorted list" a single company's own careers page gets almost
  for free (it only ever has to dedupe its own handful of offices) is what
  this makes possible in aggregate, too. Filtering is an exact match via
  `json_each`, not a LIKE, since it's a real dropdown of real values now.

  **`countries` was silently dropped on every sync since the day it
  shipped (found and fixed 2026-09-16, live user report).** `countries`
  was added to `schema.sql`, to `JobPosting.row()`, and to the one-time
  `backfill_countries.py` script - but `store.py`'s `_POSTING_COLUMNS`
  (the literal list of columns `upsert_posting` actually writes on every
  INSERT/UPDATE) was never updated to include it. The one-time backfill
  gave the pre-existing corpus its ~85% resolution; every posting synced
  or changed from 2026-09-07 onward silently got `countries = NULL`
  instead, invisible unless you filtered by country. A user searching
  country=USA + posted-within-7-days saw the eligible pool collapse from
  roughly 300-400/day to single digits starting 2026-09-08 (one sync
  cycle after the feature shipped) - by 2026-09-16, 60,456 of 82,655
  postings (73%) had no country at all, versus the ~15% geo.py's own
  numbers above predict. Diagnosed by testing `infer_countries()` directly
  against real "New York, NY, United States"-style location strings from
  the affected rows - it resolved every one correctly, proving the
  inference logic itself was fine and the bug was purely in what
  `_POSTING_COLUMNS` persists. Fixed by adding `"countries"` to that
  tuple; `backfill_countries.py` (idempotent, safe to re-run) recovered
  the ~9 days of silently-dropped data in ~4s. `job_portal/tests/
  test_store.py` (new) covers persistence on both the INSERT and UPDATE
  paths, recomputation when `locations` changes, and the actual
  `search_count()` symptom end to end - all four confirmed to fail
  against the pre-fix code. Live: USA + posted-within-7-days went from 43
  postings to 4,949 after the backfill; unresolved countries dropped from
  60,456 to 12,138 (~15%, matching geo.py's documented rate). Restarted;
  dashboard and public URL both 200 (the process's own `/health` reads
  503/"critical" right now, but that's the pre-existing overly strict
  `sync` health check flagged separately below, not a regression from
  this fix - the app is actually up and serving real traffic).
- **The result count is a real, separate COUNT(*), not len(rows) (2026-09-07).**
  `search()` caps at `f.limit` (Max results), so once a search matched more
  than that, the old `len(rows)` count was silently just whatever "Max
  results" happened to be set to, shown as if it were the true total.
  `search_count()` runs the same `_build_clauses()` WHERE clause through a
  plain `COUNT(*)`, no LIMIT, so "Found 71,851 jobs matching your criteria"
  is accurate even when only 100 are actually rendered below it.

### Basic vs. advanced (dashboard.html, added 2026-09-06)

The sidebar's filter cards used to be one long flat stack - "Search" (with
keywords, location, AND exclude words/company/exclude-company all in the
same card), then Workplace, Seniority, Pay, Posted, and Source & type each
as its own always-visible card. Read as overwhelming at a glance, with
nothing distinguishing the two fields you'd set on every search from
everything else.

Split into an always-visible "Search" card (keywords, location, country -
the ones worth seeing immediately) and one collapsible "Advanced filters"
`<details>` holding the rest (exclude words/company/exclude-company, then
Workplace/Seniority/Pay/Posted/"Source & type" as `<h3>` sub-sections inside
it, no longer separate cards).

Closed by default (changed 2026-09-07 - was open, "so nobody who already
relies on these loses sight of them"). With every advanced field expanded,
the Find Jobs button sat below all of it, which meant scrolling past the
whole filter set just to reach the button that actually runs the search - a
worse default than a returning user having to reopen a section they use
often. Find Jobs now sits right below the compact Search card.

A plain, unmodified `<details>` - unlike the mobile nav drawer (see "Mobile
navigation" below), nothing about this needs to differ by screen width, so
there is no cross-breakpoint override to get wrong.

**Section headings vs. field labels (2026-09-07).** `h2` (card titles),
`.card > summary` ("Advanced filters"), and `.adv-filters-body h3` (the
Workplace/Seniority/Pay/Posted/Source & type sub-groups) used to share the
same tiny, muted, same-weight style as the field labels and hint text sitting
right under them - a heading didn't read as a heading, it blended into the
filters it introduced. Now bold, full-ink (not muted), with a colored accent
border, so the two are visually distinct at a glance.

### Salary (`models.parse_compensation`)

`compensation` is free text ("$108K – $200K • Offers Equity", "CA$166.6K –
CA$182K", "SEK 836,400 – SEK 1,131,600"), so `comp_min` / `comp_max` /
`comp_currency` are parsed at ingest and indexed, letting the pay filter run in
SQL. Only the part before the first bullet is read - the rest is "Offers
Equity" and "70/30 split", whose numbers are not pay.

Deliberately conservative: anything it cannot read as an annual figure stores
NULL rather than a guess, because a wrong number here silently hides real jobs.
Figures under 1,000 are treated as hourly rates and rejected ($0.06/hour must
not become a salary of 0). Measured on the corpus, 721 of 759 published ranges
parse.

**Two honest limits, surfaced in the UI rather than papered over:** only about a
quarter of postings publish pay at all, and figures are **not**
currency-converted - a SEK range sorts above a USD one. Converting would need
live FX rates and a network call, and a stale rate silently mis-filtering jobs
is worse than a labelled raw number.

### Search relevance

Query words are ANDed, and each may match title, description or company - but
results are ordered by **how many query words hit the title** first. Body-only
matching is nearly worthless for relevance: searching "engineer" otherwise
returns a Revenue Analyst whose description happens to mention engineers. A
**Match job title only** checkbox makes that strict.

### Export (`export.py`)

Selected postings become `<count>_<date>_<candidate>.zip` containing one
`Company_Role.txt` per job - each opening and closing with its apply link, so a
single file is useful on its own - plus `APPLY_LINKS.txt` and `manifest.csv`
indexing the set. Filenames are collapsed to alphanumerics and de-duplicated
with a numeric suffix, since two postings can share a company and title. The
date is local, not UTC: it is read by a person looking at their own downloads
folder.

## Config (`config.py`)

Every setting is an env var (see `.env.example`), loaded from `.env` at the
repo root. Every path resolves relative to the repo root unless absolute.
Nothing about the host is baked in - that is the whole portability story.
`config.load()` returns a frozen `Config`. A blank or malformed value falls back
to its default instead of raising - `FOO=` in a `.env` is an easy mistake and
should not take down a cron job - and `JOBPORTAL_HOST_MIN_INTERVAL` is floored at
0.5s so a mistyped `0` cannot turn the crawler into a hammer.

### Schema migrations (`db.py`)

`CREATE TABLE IF NOT EXISTS` silently ignores new columns on an existing table,
so additive changes are also declared in `_ADDED_COLUMNS` and applied with
`ALTER TABLE` on every `init_db()`. That is what lets a database restored onto a
new server pick up a column added in a later version with nothing run by hand.
Append to that list, never remove from it.

## Connectors

### Authoring a new one

1. New module in `connectors/`. Implement the `Connector` protocol from
   `base.py`: `ats` (str), `board_url(token)`, `verify(http, token) ->
   BoardInfo | None`, `list_postings(http, token) -> Iterable[JobPosting]`.
2. Map the source payload into `JobPosting`. Fill what the ATS gives; leave
   the rest `None`. Put the untouched source dict in `raw`. The "source
   payload" doesn't have to be a JSON API response - iCIMS has none at all,
   and its connector parses a schema.org JSON-LD block out of plain HTML
   instead (`base.py::extract_jsonld_jobposting()`). Check for that block
   (view-source or a browser's Network tab, search for
   `application/ld+json`) before writing off an ATS with no discoverable
   API as unshippable - see CLAUDE.md's "Evaluated and not shipped" for
   why that assumption was wrong once already.
3. Export `CONNECTOR = YourConnector()` and register it in
   `connectors/__init__.py::CONNECTORS`.
4. If the ATS has one shared host with the token as a path segment
   (`boards.greenhouse.io/{token}`), add it to `commoncrawl.py::_HOSTS` and
   teach `_token_from_url` its URL shape. If instead every customer gets
   their OWN subdomain of one suffix (`{token}.icims.com`,
   `{tenant}.myworkdayjobs.com`), that's `_SUFFIX_HOSTS` instead - but only
   if a domain-wide Common Crawl query (`matchType=domain`) actually turns
   up real customer subdomains first (it didn't for Workday, so that one
   stays manual-add-only; it did for iCIMS, with 75+ in one sample).

`verify()` must be cheap - one small GET, never a full posting download. It
doubles as the liveness check discovery and re-verification depend on.

### Current connectors

| ATS | Endpoint | Auth | Paged | Notes |
|---|---|---|---|---|
| greenhouse | `boards-api.greenhouse.io/v1/boards/{t}/jobs?content=true` | none | no | `content` is HTML-entity-encoded, unescaped in the connector; `updated_at` per job |
| lever | `api.lever.co/v0/postings/{t}?mode=json` | none | no | description = `description` + `lists[]` + `additional`; `createdAt` is epoch ms; `workplaceType` gives remote |
| ashby | `api.ashbyhq.com/posting-api/job-board/{t}?includeCompensation=true` | none | no | no incremental handle; `isRemote` boolean; comp often absent even when requested |
| workable | `apply.workable.com/api/v1/widget/accounts/{t}?details=true` | none | no | full HTML description in the list call; `telecommuting` is the remote flag |
| smartrecruiters | `api.smartrecruiters.com/v1/companies/{t}/postings?limit=100&offset=N` | none | yes | **no description in the list** - one detail call per posting; see StillListed below. `location` carries explicit `remote`/`hybrid` booleans |
| workday | `{t}.{dc}.myworkdayjobs.com/wday/cxs/{t}/{site}/jobs` (POST) | none | yes | **no description in the list**, same StillListed treatment as SmartRecruiters, but with no per-posting timestamp either - see "Workday" below |
| icims | `{t}.icims.com/jobs/search?ss=1&in_iframe=1&pr=N` (HTML, not JSON) | none | yes | **not an API at all** - list and detail are both plain HTML; detail embeds a schema.org JobPosting as JSON-LD. See "iCIMS" below |

### Paying for descriptions only when needed (`base.StillListed`)

Greenhouse, Lever, Ashby and Workable all return the description in the list
call. SmartRecruiters and Workday do not, so a full record costs **one HTTP
request per posting** - at one request per second that is over two hours for
a single 20,000-role enterprise board, every sweep, forever.

`list_postings` therefore takes an optional `skip_detail(external_id,
fingerprint, posted_at)` callback and may yield `StillListed(external_id)`
instead of a `JobPosting`. The sweep counts that id as seen - so it is never
mistaken for a closure - and moves on without fetching. `sync.py` owns the
policy and answers true when either:

  * the store already holds the posting with the same fingerprint
    (SmartRecruiters uses `releasedDate`, mirrored into `updated_at`;
    Workday uses `externalPath` itself - see below for why), or
  * it is older than the ingest age cap and would be discarded on arrival -
    no point paying a request to download something we are about to throw away.

`MAX_DETAIL_FETCHES` additionally caps fetches per board per run; anything over
budget is reported StillListed and picked up next run, so a first sweep of a
huge board is spread out instead of blocking everything behind it.

Measured: AbbVie's 1,866 postings cost **zero** detail requests once current.

### Workday (`connectors/workday.py`, added 2026-09-06)

Verified against a real live board (adobe.wd5.myworkdayjobs.com,
`external_experienced` site, 725-745 open postings across the session) before
being written - the connector's own module docstring has the full reasoning;
this is the summary.

**Three pieces of config, not one token.** Every other connector's token is
one slug living at one shared host (`boards.greenhouse.io/{token}`...).
Workday has no shared host - each company gets its own subdomain
(`{tenant}.{datacenter}.myworkdayjobs.com`), and the datacenter segment
(`wd1`, `wd3`, `wd5`, `wd101`...) is assigned per company, not guessable from
the tenant name. Rather than touch the `Connector` protocol or add a
`boards.config_json` column (the original plan, before this was actually
built), all three are packed into one token string:
`"{tenant}.{datacenter}:{site}"`, e.g. `adobe.wd5:external_experienced`.
`cli.py`'s `--add` already splits on the first colon only, so
`--add workday:adobe.wd5:external_experienced` needed no changes there.

**Onboarding is manual, not bulk-discovered.** There is no single host to
mine tokens from the way `commoncrawl.py::_HOSTS` does for the others - only
thousands of distinct per-company subdomains. Add a board by reading its
tenant/datacenter/site off the company's own real careers page URL and
running `--add workday:...` by hand. This matches the effort already
flagged for Workday before it was written: real reach, real per-board setup
cost.

**No usable change signal in the list.** SmartRecruiters' list gives a real
per-posting timestamp (`releasedDate`) cheap enough to compare against what
is stored and skip a needless detail fetch. Workday's list gives none - just
title, `externalPath`, a human string like "Posted 3 Days Ago", and the
requisition id. `externalPath` itself is used as the fingerprint instead: it
is stable across sweeps for an unmodified posting, and Workday visibly
changes it (a new numeric suffix) when a requisition is edited significantly
- not a perfect signal, but a real one, and the only one available without
paying for a detail fetch. The tradeoff: a content-only edit that leaves the
path alone will not be picked up until the connector is asked to prove it
wrong. Verified end to end: two real syncs of the Adobe board 150 postings
apart both reported `changed=0` for everything already stored, and each
picked up a genuinely different 150 postings rather than re-spending its
budget on the same first page - `"Posted N Days Ago"` is parsed into an
approximate ISO date so the existing age-cap skip works too, without a
detail fetch either.

`location`/`additionalLocations` on the detail response give real place
names (including a literal "Remote ..." string for remote roles, same
`looks_remote()` heuristic Greenhouse's free-text location already uses) -
better location data than SmartRecruiters gets from its own list.

**One ATS quirk worth knowing if this needs touching again:** a bad *site*
in the token gets a clean 404 from Workday; a bad *tenant* (with an
otherwise-valid datacenter) gets a 422, which `http.py` treats as a generic
`FetchError`, not `NotFound`. `verify()` catches both as "not a board" -
Workday is simply inconsistent about which status code means which.

### iCIMS (`connectors/icims.py`, added 2026-09-07)

The first connector against a plain HTML site rather than a JSON API - a
real browser's Network tab (not curl, which can't see a client-rendered
page's own network calls) confirmed there IS no JSON endpoint here at all:
every path that looked promising (`?mode=json`, `/graphql`, `?pr=0`) came
back with the identical HTML shell. What a plain HTTP client CAN read: the
list page's own server-rendered HTML (job links, no description), and each
job's detail page, which embeds a schema.org `JobPosting` as JSON-LD - the
same structured block Google for Jobs consumes, so it's a stable,
designed-for-scraping channel rather than a fragile reverse-engineered one.
`connectors/base.py::extract_jsonld_jobposting()` does the actual parsing,
written to be shared with any future connector in the same situation (it
already handles a page carrying more than one `ld+json` block by picking
the one whose `@type` is exactly `"JobPosting"`).

Verified against two real, currently-live boards
(`jobs-roomandboard.icims.com`, `careers-quest.icims.com`) end to end,
including a second sync of both to confirm StillListed actually skips
already-stored postings (`changed=0` on the second run, no wasted detail
fetches).

**No shared host, same problem as Workday, opposite answer.** Every
company gets its own `icims.com` subdomain, which IS the token - there's no
single `{host}/{token}` shape to mine. Workday's version of this problem
was left manual-add-only because a domain-wide Common Crawl query for
`myworkdayjobs.com` found nothing. The identical query for `icims.com`
found 75+ real customer subdomains in one sample (after filtering out
`www`, `www2`, `www3`... - a numbered load-balancer series, not customer
boards, confirmed 301-redirecting - and one `www.company.icims.com`-shaped
nested mirror), so iCIMS gets the bulk-discovery treatment the other five
connectors already have. `discovery/commoncrawl.py` grew a second matching
mode for this (`_SUFFIX_HOSTS` + `_token_from_suffix_url()`, using CDX's
`matchType=domain` instead of the `{host}/*` query the original `_HOSTS`
dict uses) - the existing six connectors' own discovery is unit-tested
unchanged by the same test that checks iCIMS's.

**No usable change signal in the list, same non-answer as Workday and for
the same underlying reason:** the list page has only title/location/pay,
no timestamp, so a job's own detail URL (id + slug together) is used as
the skip-detail fingerprint instead of a real date - identical tradeoff to
`workday.py`'s `externalPath` choice, and identical honest caveat: an edit
that changes neither the id nor the slug won't be picked up until asked to
re-prove itself. The real date (`datePosted`) is still used for
`posted_at` once a detail fetch actually happens.

**One page-title quirk worth knowing if this needs touching again:** most
tenants' `<title>` is exactly `"Job Listings at {Company}"`, but not all -
NYU's Abu Dhabi board customizes it to `"NYU Jobs - ABU DHABI - Job
Listings at NYU"`. The company-name regex matches the phrase anywhere in
the tag rather than anchoring right after `<title>`, specifically because
of this real example.

### Evaluated and not shipped

- **Recruitee** - `{company}.recruitee.com/api/offers/` did not resolve for any
  token tried, and Common Crawl has no `*.recruitee.com` subdomains in the
  configured index, so there was nothing to verify a connector against.
- **Breezy HR** - `{company}.breezy.hr/json` works, but the list carries **no
  description** and the per-posting `/json/{id}` returns HTML, not JSON. A
  connector would produce description-less postings, which is precisely what
  the export and the resume scoring need. Not worth polluting the store for.
- **Personio** (added 2026-09-06) - `{company}.jobs.personio.de/xml` is real,
  public, and structured (id, office, department, `createdAt`), but
  `<jobDescriptions>` came back empty on every real company checked
  (personio.jobs.personio.de itself, plus others with open roles) - the
  full description lives only on the company's own hosted careers page, not
  in this feed. Same dealbreaker as Breezy HR.
- **BambooHR** (added 2026-09-06) - `{company}.bamboohr.com/careers/list`
  genuinely returns clean JSON (confirmed against zapier.bamboohr.com and
  sourcegraph.bamboohr.com, both currently with zero open roles) - unlike
  `embed2.php`, which returns an HTML/CSS widget snippet, not JSON. But
  Common Crawl has no `*.bamboohr.com` customer subdomains in the configured
  index either (checked both a literal `*.bamboohr.com/*` query and the
  proper `matchType=domain` form - only bamboohr.com's own marketing site
  shows up), so there was no way to find a real company with open roles to
  confirm the description field is actually populated. Same "nothing to
  verify against" problem as Recruitee, for the same reason.

- **Teamtailor** (added 2026-09-07) - has a real, documented Job Board API
  (`partner.teamtailor.com/job_boards/`), but it requires an `Authorization`
  header - a per-partner API key, not a public unauthenticated endpoint like
  every connector this project actually has. Disqualified on the same
  "public ATS endpoints only" boundary the whole project is built on, not a
  data-quality problem like the others.

Recruitee and BambooHR are worth revisiting if a company you care about
uses one, but need a real token in hand to test with - neither can be found
through this project's own discovery mechanism. Teamtailor would need a
real partner API key, a different kind of ask entirely (a business
relationship, not a technical hurdle).

**iCIMS was on this list too, initially** - a first pass (curl only) found
no reachable JSON endpoint anywhere and it was recorded here as rejected,
for the same "genuinely no API" reason Recruitee and BambooHR share. A
follow-up pass with a real browser's Network tab turned up something curl
alone couldn't see: no API, but a real, stable, schema.org JSON-LD block on
every job's detail page - see "iCIMS" above for the connector this became.
**JazzHR is the same shape and not yet built**, not rejected: a real board
(`company3.applytojob.com/apply`) loads fine and embeds the identical kind
of JSON-LD JobPosting block on its own job pages (confirmed via the same
browser pass that found iCIMS's), it just hasn't been turned into a
connector yet. `connectors/base.py::extract_jsonld_jobposting()` already
exists for exactly this reuse - building the JazzHR connector should mean
writing its own list-page parser (a different HTML shape, `applytojob.com`
subdomain-per-customer like iCIMS) and pointing it at the shared helper,
not re-solving the JSON-LD extraction problem a second time.

The real lesson iCIMS taught: "no JSON API, client-rendered HTML" is not
automatically a dead end the way it looked before that browser pass. Many
platforms embed a schema.org `JobPosting` block for Google for Jobs / SEO
reasons regardless of whether they expose a real API - that's now something
worth checking specifically (view-source or a browser's Network tab,
searching for `application/ld+json`) before writing off a curl-only "HTML
only" result as a dead end, for Taleo/SuccessFactors/ADP/Paylocity or
anything else evaluated the same way in the future.

## CLI

```
python -m job_portal initdb
python -m job_portal discover [--ats a,b] [--add ats:token ...] [--no-common-crawl]
python -m job_portal sync     [--ats greenhouse] [--board TOKEN]
python -m job_portal status
python -m job_portal health   [--json]     # pipeline health; exit 1 degraded, 2 critical
python -m job_portal boards   [--ats greenhouse] [--all]
python -m job_portal postings [--ats] [--board] [--query TEXT] [--open] [--limit N]
python -m job_portal purge    [--days N]
python -m job_portal maintenance
python -m job_portal web      [--host H] [--port P] [--reload]   # host defaults to JOBPORTAL_WEB_HOST
```

`manage.sh <cmd> [args]` is the wrapper cron and operators use. It also owns the
dashboard process:

```
./manage.sh start|stop|restart     detached background server
./manage.sh boot                   start unless stopped on purpose (cron calls this)
./manage.sh status                 process state, then the data summary
```

**Intent is persisted, not inferred.** `stop` writes `.run/web.disabled`;
`start` removes it. `boot` - which the `@reboot` and hourly crontab lines call -
does nothing while that file exists. That is what separates "it died" from "I
turned it off": a crash or a reboot brings the dashboard back, a deliberate
`stop` stays stopped until someone starts it again. Without the flag, the
keep-alive would undo every manual stop within the hour.

Verified against real cron, not just by calling `boot` by hand: after a
`kill -9` the dashboard was back 100 seconds later, and after a manual `stop` it
was still down through the next tick, with `not starting: stopped by hand` in
`logs/cron.log`.

Four details in there are deliberate:

- **The listening socket is the source of truth for "which process is the
  dashboard".** A pidfile goes stale, and a command-line pattern also matches
  the `setsid nohup ... -m job_portal web` launcher - which is exactly how the
  first version of this came to kill the wrapper, report "stopped", and leave
  the real server running. `web_pid()` asks `ss -ltnp` for the port first and
  only then falls back to the pidfile and a process scan.
- **`start` waits for the bind address.** With `JOBPORTAL_WEB_HOST=tailscale`
  the address comes from `tailscale ip -4`; at boot tailscaled may not have one
  yet, so an `@reboot` start would lose a race nobody is watching. It retries
  for up to 60s.
- **`status` still passes through to `job_portal status`.** Cron entries and the
  docs already call it for the data summary; the process line is prepended
  rather than replacing it.

### Health checks (`health.py`)

`GET /health` and `job_portal health` both call `health.assess()`. It replaced
a hardcoded `{"ok": true, "open_postings": N}` that could not tell a fresh
pipeline from one that had silently stopped days ago. The report is one
`status` - `healthy` | `degraded` | `critical`, the worst of eight independent
checks - plus each check's own status and a one-line `detail`:

- **sync** - age of the last full sweep's `finished_at` (`boards_total >=
  SYNC_FULL_SWEEP_MIN_BOARDS`, currently 100 - excludes a targeted
  single-board debug run from counting); degraded past 30h (missed the
  daily run), critical past 54h. Deliberately NOT gated on the run's `ok`
  flag (fixed 2026-09-16, see below) - `_check_boards` and `_check_last_run`
  already cover board-level and last-run failure signals, each capped at
  degraded.
- **running** - a run row with `finished_at IS NULL`. If a later run finished
  since, it is an orphan from a past crash: degraded if under 48h old, just a
  noted "safe to delete" line if older. If nothing newer finished, it is the
  current run: degraded past 6h, critical past 24h. This is the stale-run
  detection - a crashed cron used to leave a NULL `finished_at` and nothing
  noticed.
- **last_run** - most recent finished run's `ok` flag; degraded if it failed.
- **boards** - live counts of active boards with `consecutive_failures > 0`
  and boards in `sweep_status = 'suspect_partial'` (the partial-sweep guard);
  degraded past 20 failing or 5 holding closures. Also reports (informational,
  already inside the failing count) how many have `last_failure_kind =
  'not_found'` - a board confirmed gone by two consecutive 404s, postings
  already closed, not a silent stale-link risk.
- **open_postings** - current open count vs a rolling baseline: the oldest run
  within 8 days that recorded `runs.postings_open` (an add-only column
  `finish_run` now snapshots on every run). Degraded at a 15% drop, critical
  at 30%. No baseline yet -> healthy and says so.
- **disk** - free space on the DB's filesystem; degraded under 5 GB, critical
  under 2 GB. Also reports the live DB size.
- **backup** - newest `job_portal-*.db.gz` age in `cfg.backup_dir`
  (`JOBPORTAL_BACKUP_DIR`, default `<repo>/backups`, where `scripts/backup.sh`
  writes); degraded past 60h. Capped at degraded - a stale backup is a risk,
  not an outage.
- **offsite_backup** - age of the `.offsite_last` stamp `scripts/backup.sh`
  writes after each successful encrypted push. Not configured
  (`JOBPORTAL_RCLONE_REMOTE` empty) -> healthy and says so; configured but
  never pushed, or last push over 72h ago -> degraded.
- **fit_index** - informational (nothing schedules an index rebuild, so
  staleness never escalates), but a `fit_operations` row stuck `queued` /
  `assessing` over an hour is degraded. **Real bug (found 2026-09-16):**
  this checked for status `running`, which `matching/persistence.py`
  never actually writes - the real in-progress status is `assessing` (see
  `claim_next()`). Wrong since the check was introduced (`9a98364`), so
  the one failure mode it exists for - a worker dying mid-assessment,
  leaving a row stuck in `assessing` - was silently unmonitored; only a
  stale `queued` row was ever caught. Fixed by matching the real status
  string. `job_portal/tests/test_health.py`'s `FitIndexStuckDetection`
  class covers it, confirmed to fail against the pre-fix code.

`/health` returns HTTP 503 only on `critical` (200 for healthy and degraded),
so an uptime monitor reacts to a real outage but not to a held closure or a
slipped backup. `ok` in the body is `status != "critical"`. The CLI exits
0/1/2 so a future cron line can `job_portal health || mail ...` once actual
alerting exists - that, and `systemd --user` supervision, are the parts of
the reliability plan's "make service health observable" item still open;
this fix is the observable surface they would read.

Thresholds are module constants in `health.py`, tied to the cron cadence in
"Scheduling" above - change them together.

**`sync`'s `ok = 1` requirement made it CRITICAL for 6 straight days
despite a healthy pipeline (fixed 2026-09-16, found investigating a real
user report).** `sync.py` sets a run's `ok` flag to `stats["boards_failed"]
== 0` - literally zero board failures across the whole sweep. At ~3,340
boards hitting real external ATS endpoints, that bar is never actually
clean: real numbers from the affected week were 4-7 failed boards per run
(0.1-0.2%), almost all permanently dead boards (a company renamed or
removed its careers page) that the `confirmed_gone` mechanic already
closes out gracefully - not evidence anything was wrong. Because
`_check_sync` only counted `ok = 1` runs as "a sync happened," the health
endpoint reported CRITICAL (`/health` returning 503) for 6 consecutive
days while a full sweep kept completing daily and ingesting thousands of
new postings each time. Fixed by making `_check_sync` count any completed
full sweep (`finished_at IS NOT NULL AND boards_total >=
SYNC_FULL_SWEEP_MIN_BOARDS`) regardless of `ok` - board-level failures
already have their own appropriately-capped (degraded, never critical)
signals in `_check_boards` and `_check_last_run`, so `sync` no longer
duplicates and over-escalates that same information. `job_portal/tests/
test_health.py` (new, 8 cases) covers the exact real scenario, a single-
board debug run not counting as a fresh sweep (and not masking a real
stale one), and the existing stale/critical/healthy staleness bands - 5
of the 8 confirmed to fail against the pre-fix code. Live: `job_portal
health` now reports `healthy` (was `critical`) with the real database.

### Backups (`scripts/backup.sh`)

3-2-1: the live DB, rotating local `.backup` copies, and an encrypted copy
off the box.

- **Snapshot + verify.** `sqlite3`'s online `.backup` (via a short Python
  block) takes a consistent snapshot even mid-sync. Before anything else uses
  it, the copy is opened read-only and run through `PRAGMA quick_check` plus a
  `postings`/`boards` row count - a backup that will not open is worse than
  none because it hides that there is no backup. Only then is it gzipped and
  the local set pruned to `keep-count` (cron passes 7). Prune happens *after*
  the new copy verifies, so a run that dies mid-backup never drops you below
  `keep-count` good copies.
- **Offsite (opt-in).** When `JOBPORTAL_RCLONE_REMOTE` is set, the verified
  `.gz` is `gpg --symmetric --cipher-algo AES256` encrypted with the key in
  `JOBPORTAL_BACKUP_PASSPHRASE_FILE` (`.backup_passphrase`, gitignored, made
  by `./scripts/backup.sh --init-key` once - **losing it means the offsite
  archives cannot be decrypted**), `rclone copy`d to the remote, and the
  remote pruned to `JOBPORTAL_OFFSITE_KEEP` (14). A `<backup-dir>/.offsite_last`
  stamp is written on success; `health.py`'s `offsite_backup` check reads it.
  The local plaintext `.gz` stays for a fast local restore; the `.gpg` is
  removed locally once it is in the remote. **No key -> the offsite step is
  skipped with a warning, never a plaintext upload.** The local backup always
  runs regardless.
- **`rclone`** is a plain binary in `bin/` (gitignored, like the project keeps
  nothing from a package manager); `bin/rclone config` creates the remote.
  `JOBPORTAL_RCLONE_CONFIG` overrides the config path, else rclone's own
  default.
- **Prove it restores.** `scripts/restore_drill.sh` pulls the newest offsite
  archive, decrypts it, runs a full `PRAGMA integrity_check`, and checks its
  `postings`/`boards`/`runs` counts are within 80-105% of the live DB (the
  backup predates recent activity, so a little lower is expected; a lot lower,
  or higher, fails). Writes only to a temp dir. Run it by hand periodically or
  from a monthly cron.
- `backup.sh` and `restore_drill.sh` read `.env` themselves (cron does not),
  with python-dotenv's semantics: a var already in the environment wins, `.env`
  only fills gaps.

## Scheduling

cron. Full `sync` daily, `discover` weekly - see `README.md`. An in-process
scheduler (arq, like tailorbird) is only worth adding if a consumer ever needs
to trigger a run on demand.

## Roadmap

### Phase 1 - done

Shared HTTP client; Greenhouse/Lever/Ashby connectors; schema; `sync` with
change + closure detection; Common Crawl discovery; CLI; `maintenance`;
migration SOP + backup script. Live run: 150 boards, 4,696 postings.

### Done since Phase 1

The dashboard, retention, resume scoring and ZIP export are built (see their
sections above), along with a code-review pass whose findings are recorded in
"Bugs found and fixed" below.

### Phase 2 - discovery breadth + incremental + observability

The single biggest gap is coverage: one capped Common Crawl pass yields ~150
boards, not the thousands that exist. Nothing about the pipeline changes -
only how wide the net is cast.

- **CDX pagination** (`discovery/commoncrawl.py`). The index query is capped at
  `JOBPORTAL_DISCOVERY_LIMIT` URLs/host and Greenhouse/Lever URLs in the crawl
  are deep job-detail pages that collapse to few tokens. Use the CDX server's
  `&page=N&pageSize=` to walk the *whole* result set for a host, not the first
  slice. Expect the run to take much longer - make it resumable (persist a
  per-host page cursor) so a killed run picks up where it stopped.
- **Multiple crawl snapshots.** `JOBPORTAL_CC_INDEX` names one monthly crawl.
  Iterate the last N indexes (list at `index.commoncrawl.org/collinfo.json`)
  and union the tokens - each crawl saw different sites.
- **Talent-network seed source.** Getro- and Consider-powered VC/accelerator
  job boards enumerate portfolio companies and link straight to their
  Greenhouse/Lever/Ashby boards - a dense, high-signal seed. Add a module that
  returns the same `{ats: {token}}` shape `candidate_tokens()` does and fold it
  into `run_discovery` next to Common Crawl.
- **Sitemap / careers-page resolver** for companies added by hand: follow a
  `careers.acme.com` redirect or `sitemap.xml` to the ATS board behind it.
- **Timestamp-filtered incremental sync.** Greenhouse (`updated_at`) and Lever
  (`createdAt`) can be asked for only postings changed since the last
  successful sweep, cutting payload on large boards. Ashby has no such handle -
  it stays full-list-diff. Correctness already holds via `content_hash`; this
  is purely a bandwidth optimization, and closure detection still needs a
  periodic full sweep (e.g. incremental daily, full weekly).
- **Richer health output.** Mostly done - see "Health checks (`health.py`)"
  above: `job_portal health [--json]` and a real `GET /health` with sync
  freshness, stuck/orphan run detection, board-failure and suspect-partial
  counts, an open-posting rolling baseline, disk and backup age. Still open:
  per-board staleness (age of `last_success_at`) and a "boards not seen in N
  days" list; surfacing `runs.notes` errors in `status` instead of only the
  log; and the alerting/`systemd --user` side of the reliability plan's
  "make service health observable" (the CLI's 0/1/2 exit code is the hook a
  cron `|| mail` would use).
- **`tests/` with recorded ATS fixtures.** Freeze a real payload per connector
  and assert the normalized `JobPosting` shape, hashing, revision detection,
  and closure logic offline.

### Phase 3 - wider ATS coverage + the read surface

- ~~**Tier 2 connectors:** SmartRecruiters, Workable, Recruitee, Breezy HR.~~
  Done for the two that verified against a real board - SmartRecruiters and
  Workable are both in "Current connectors" above. Recruitee and Breezy HR
  were evaluated and explicitly not shipped (see "Evaluated and not
  shipped") - not a gap, a real answer. Workday shipped separately, below.
- **JazzHR connector.** Same shape as iCIMS (see "iCIMS" above) - no JSON
  API, but a real schema.org JobPosting JSON-LD block on every job's detail
  page, confirmed live against `company3.applytojob.com/apply`. What's
  missing is the JazzHR-specific piece only: a list-page parser for
  `applytojob.com`'s own HTML shape (subdomain-per-customer, like iCIMS,
  so `discovery/commoncrawl.py::_SUFFIX_HOSTS` needs a second entry too -
  check real Common Crawl coverage for `applytojob.com` before assuming it
  bulk-discovers as well as icims.com did). `extract_jsonld_jobposting()`
  in `connectors/base.py` already exists for the shared part - do not
  re-solve that half.
- **Check Oracle Taleo / SAP SuccessFactors / ADP / Paylocity for the same
  JSON-LD pattern before assuming they're unshippable.** iCIMS looked like
  a dead end under a curl-only check (client-rendered, no API) and turned
  out not to be - a browser's Network tab, or just view-source searching
  for `application/ld+json`, on a real board of each is the actual test;
  guessing from how the platform "generally works" isn't (see "Evaluated
  and not shipped" for the Taleo attempt that hit a bot-protection wall
  and never got a real answer either way).
- **JSON read API.** The dashboard covers the human case; a consumer on another
  host still needs `GET /postings?since=&status=&ats=&q=&limit=` and
  `GET /postings/{id}` returning the normalized record, behind an optional
  bearer token. Read-only, no write path, and unnecessary while the consumer is
  co-located and can read the SQLite file directly.
- **Saved searches / alerts.** Persist a filter set plus a resume, and report
  what is new since the last look. The pieces (`Filters`, scoring, `first_seen_at`)
  already exist; what is missing is somewhere to store a profile.
- **Age cap per search profile.** `JOBPORTAL_MAX_POSTING_AGE_DAYS` is global.
  Someone hunting a rare senior role may want a wider window than someone
  scanning for anything new this week.
- **Near-duplicate grouping.** Companies routinely post one role once per
  location - Affirm lists the same staff backend role three times - which
  clutters a result page. Group by `(company_name, title)` and show the location
  set once.

### Phase 4 - enterprise + disaster recovery

- ~~**Workday connector.**~~ Shipped 2026-09-06 - see "Workday" under
  Connectors above for the real shape it turned out to need. The
  `boards.config_json` column this bullet expected turned out unnecessary:
  all three pieces of per-company config pack into the existing `token`
  string with no schema or protocol change. No anti-bot friction was hit
  either - the project's normal User-Agent and request pattern worked
  against a real board with no special headers.
- **DR rebuild tooling.** A command that rebuilds `boards` from scratch via
  discovery and re-syncs, for the case where the DB is lost and no backup is
  current. Postings history is unrecoverable in that case; boards are not.
- **`MIGRATION_SOP.md` dry-run** on a genuinely fresh box, timed and corrected.

## Bugs found and fixed (review pass, 2026-09-02)

Recorded because each was invisible in normal operation and could recur:

1. **HTTP cache key ignored query parameters** - the worst of them.
   `verify()` fetches `/boards/{t}/jobs?content=false` and `list_postings()`
   fetches `?content=true`; keyed on the bare URL they shared one cache row
   (200 rows for 150 boards proved it). A 304 could hand the description-free
   body to a sweep and wipe every description on that board. The key now
   includes the query string.
2. **404s tripped the circuit breaker** - a run of dead tokens on a shared host
   opened the breaker and starved live ones. A host that answers is healthy;
   404/410 now raise `NotFound` and leave the failure counter untouched.
3. **Ashby `isRemote` conflated hybrid with remote** - 871 hybrid roles were
   labelled remote. `workplace_type` now carries the real value.
4. **Ashby compensation was read from the wrong level** - the primary lookup
   `job["compensationTierSummary"]` never existed; the field is nested under
   `compensation`.
5. **`locations` was hashed in source order** - Greenhouse returns a job's
   offices in no guaranteed order, so a reshuffle would log a content revision
   every sweep with nothing actually changed. Hashing sorts first; the stored
   column keeps display order.
6. **`.get(key, [])` returned None** when a key existed with a null value,
   crashing the connector. `as_list()` is now used throughout.
7. **`html_to_text` never called `parser.close()`**, dropping trailing text.
8. **`config._int`/`_float` crashed on a blank env var** - `FOO=` in a `.env`
   would take down a cron job. They fall back to the default.
9. **`asdict()` deep-copied the ~12 KB `raw` payload** for every posting only to
   discard it.
10. **`discovered_via` was hardcoded to `commoncrawl`**, mislabelling manual
    `--add` entries.
11. **Discovery ran one `SELECT` per candidate** - fine at 300, not at 50,000.
12. **`runs.notes` could grow unbounded** from a wide discovery run's error list;
    capped at 200 entries plus a count.
13. **A reopened posting was counted as `changed`** even with identical content;
    it now reports `reopened` and writes no revision row.
14. **`--query` did not escape LIKE wildcards**, so `%` matched everything.
15. **Zero-count boards displayed as `?`** because `0 or '?'` is `'?'`.
16. **`_changed_fields` compared raw values while the hash compared normalised
    ones**, so a revision row could record a changed hash with an empty
    `changed_fields` list. Both sides now go through
    `models.normalize_hash_value`, which accepts either the live attribute
    (list, bool) or the stored column (JSON string, int) - so the two can never
    disagree about what "the same" means, and an empty diff on a changed hash is
    now impossible.

## Operational notes

**A full sweep is now minutes, not seconds.** 386 boards, and SmartRecruiters
costs one list request per 100 postings even when every detail fetch is skipped.
In steady state expect roughly 8 minutes for `sync` with no arguments; the
dashboard's refresh button shows per-board progress throughout. `--ats` narrows
it when you only want one platform.

**The biggest SmartRecruiters boards fill in over several runs, newest first.**
Accor and AECOM each list over 4,000 roles; `MAX_DETAIL_FETCHES` takes 150 per
run, so full coverage takes a couple of weeks of daily syncs rather than one
sitting. That is benign rather than a gap, because **the SmartRecruiters list is
ordered newest-first** (verified: ages 0, 1 and 13 days at offsets 0, 200 and
800). Postings already stored answer `skip_detail` for free, so each run spends
its budget on the next 150 *freshest* unfetched roles and the old tail backfills
behind them - today's openings arrive today. Everything not yet fetched is
reported StillListed, so nothing is mistaken for a closure meanwhile.
`MAX_PAGES` stops the list walk at 4,000 postings.

**`postings_skipped_old` counts age rejections from both places.** For
SmartRecruiters the rejection happens inside `skip_detail`, within the
connector, so it never reaches the sweep loop; without the counter that feeds it
back, a run would report `0` skipped-as-old while silently dropping thousands.
Measured on AbbVie: `seen=1865 new=150 old=116`.

**Many discovered boards are abandoned.** Of 55 SmartRecruiters boards, a large
share have no posting newer than 2022. They stay in `boards` (a quiet board is
normal and may wake up), cost one cheap list request per sweep, and contribute
nothing to `postings` because the age cap rejects every row - at zero detail
requests, which is exactly what skip_detail is for.

## Testing notes

No formal suite yet - a `tests/` dir with recorded ATS fixtures is the top
Phase 2 item. Everything below was verified against the live corpus.

**Sign-on + Phase 2 (2026-09-03).** The gate was checked from the outside with a
cookie jar: the intro page is public and renders live counts; `/jobs` anonymous
returns 303 to `/?next=%2Fjobs` (deep link preserved); `/search`, `/export` and
`/refresh` anonymous return 401; a wrong password returns 401 with the same
message as an unknown user; a correct one sets an `HttpOnly; SameSite=lax`
cookie whose payload is only `{"slug":"sundar"}` and redirects to `/jobs`, where
the header shows the account and its admin badge; `/` while signed in redirects
to `/jobs`; sign-out clears the cookie and `/jobs` redirects again. Both new
connectors were verified against live boards before being written into the
registry (Workable: 22 postings with full 6 KB descriptions; SmartRecruiters:
1,866 postings costing zero detail requests once current). Filters were driven
through the running app - seniority, exclude-words, minimum salary, department,
exclude-company, workplace+date combined, and all five sort orders. A signed-in
end-to-end run ranked a backend CV across all four active platforms and exported
`4_2026-09-03_Sundar_Pichai.zip`.

**Review pass (2026-09-02).** Re-verified after the fixes above: a full sweep of
all 150 boards reported `150/150 ok, 0 new, 0 changed, 0 closed` - fully
idempotent, which is what proves fix 5 (before it, every posting re-registered as
changed). Retention was checked with planted rows: a posting last seen 8 and 21
days ago was purged with its revisions; a posting first published in 2019 but
seen today survived. The empty-board guard was checked by simulating a zero-result
sweep against a board holding an open posting - the posting stayed open. Fit
scoring was checked both ways: an engineering CV ranks platform/backend roles
first, an unrelated nursing CV ranks *Nurse Care Coordinator* first. Export was
checked end to end - `4_2026-09-02_Sundar_Pichai.zip` containing four
`Company_Role.txt` files (including a `_2`/`_3` collision suffix for a role
posted three times), each opening and closing with its apply link, plus
`APPLY_LINKS.txt` and `manifest.csv`.

**Phase 1** was validated manually against live boards:
full-limit Common Crawl discovery harvested 299 candidate tokens and verified
150 live boards; a full `sync` ingested 4,696 postings across all 150 with
zero board failures; an immediate re-sync was fully idempotent
(`new=0 changed=0 closed=0`); a forced field mutation produced exactly one
`changed` + one revision row; a synthetic vanished posting was closed with
`closed_at`; re-verifying all 150 boards after the circuit-breaker fix
returned 150 verified / 0 dead / 0 transient. A `tests/` dir with recorded
ATS fixtures is a Phase 2 task.

## Flockara unified identity (2026-09-20)

Optional single sign on with flockara.com plus account linking, off by default.
Logic in `job_portal/flockara.py`, routes in `flockara_web.py` (built by `make_router`,
included from `web.py`), tests in `job_portal/tests/test_flockara.py`. Inert unless
`FLOCKARA_SHARED_SECRET` is set and `FLOCKARA_FLAGS` has `unified_identity` on. Full
design, rollout and rollback live in tailorbird-web `docs/workspace.md` and `docs/identity.md`.
Job Portal side facts: OAuth Authorization Code with PKCE as client of flockara.com and, for
account linking only, as the server that proves a Job Portal password; Flockara created
accounts are `users.flockara_managed = 1` with no usable password and are skipped by
`accounts.verify` and the email uniqueness checks; SSO sessions carry `via`, a one hour `exp`
and `se` (compared to `users.flockara_sso_epoch`, which Flockara bumps over the signed
`/flockara/backchannel` to end only Flockara minted sessions); administrators cannot use SSO
unless `FLOCKARA_SSO_ALLOW_ADMIN=1`. Legacy login and `/create-account` approval are unchanged.

## Search, work authorization and UI pass (2026-09-21)

**Keyword search is word aware and indexed.** Substring LIKEs were the biggest relevance
gap: "ai engineer" matched "maintain" and "email" (9,195 US results, really just "engineer"),
"java" matched JavaScript, and excluding "intern" dropped every posting mentioning "internal"
or "international". `textmatch.py` parses the query (AND of groups; `"quoted phrase"`; upper
case `OR` or `|` between terms) and matches whole words with a few endings allowed (engineer
finds engineering, intern excludes internships). `fts.py` adds `postings_fts`, an FTS5 index in
external content mode (index only, about 50 MB, built in 14 s), kept in step by three triggers;
the update trigger fires only on title, company or description changes, so the per sync
`last_seen_at` touch costs nothing. Tokenizer is unicode61 with `+` and `#` inside words (C++,
C#) and deliberately no stemming (Porter turns "internal" into "intern"); endings are expanded
explicitly in `textmatch.fts_query`. It is created, with its triggers, in one transaction by
`fts.ensure()` from `init_db`, never from schema.sql, because an external content trigger that
deletes a row the index never held corrupts it. If the index is missing, search falls back to
LIKE plus the `wordhit()` SQL function (registered on every connection in `db.connect`), which
gives the same answers slowly; `test_keyword_search.py` checks the two paths agree. Keyword
searches went from 0.8 to 11 s to 0.02 to 0.3 s. Repair: `fts.rebuild(conn)`.

**Result cache (`search._cached`).** Identical queries are answered from memory for 5 minutes.
The key includes the database and WAL files' mtime and size, so any commit (sync, purge, a
test) is never served stale. `_cutoff_iso` rounds the posted-within cutoff down to the hour,
otherwise the key changed every second. A repeated default search went from 1.0 s to 0.01 s.

**Work authorization (`workauth.py`, `postings.work_auth`).** A bitmask read from each
description at ingest (`models.row`): 1 citizenship or green card (or US person / ITAR) required,
2 security clearance, 4 no visa sponsorship (so no F-1 OPT / STEM OPT), 8 sponsorship or OPT
welcome, 16 E-Verify. Rules work per sentence, after "U.S." style initialisms lose their dots, and
skip EEO boilerplate, "company sponsored 401(k)", "executive sponsorship", "background
clearance", "CPT codes" and similar; a yes with a caveat ("We do sponsor visas. Not for every
role") stays a yes. Calibrated on 20,000 real US postings; every rule and guard has a real
sentence in `test_workauth.py`, and disabling any guard fails a test. `backfill_work_auth.py`
recomputes the column (re-run it after a rule change; 106 s for 75,769 open postings). The
dashboard's Search card has four selects (citizenship, clearance, sponsorship, E-Verify) plus a
"Set for F-1 OPT / STEM OPT in the US" preset; hide only removes postings that state the
restriction, so a posting that says nothing is never hidden. Results and the drawer show the
signals as tags.

**Avoiding duplicates.** "Hide jobs I already sent to Tailorbird or downloaded" (Search card)
removes every posting in `downloads` or `job_flockara_status` for this user, including the same
role's other location variants (by dedupe fingerprint).

**Dashboard behaviour.** The page runs a search on arrival instead of opening empty, and the
last filters are remembered per browser in localStorage (never the resume); Reset filters clears
them. Only the newest search paints results (a sequence number), so the arrival search cannot
overwrite one the person started. The "Tailor N selected" button re-counts on a `jp:results`
event (it listened for an htmx event that never fires here). Country deliberately stays "Any"
by default: about 15% of postings, many "Remote", have no inferred country and a US default
would hide them.

**Look.** Cards lost the 3px coral top edge and the coral rule under every heading (pages read
red and orange); headings are sentence case, hints normal weight, inputs no longer inherit the
label's bold, the filter cards have real gaps, the disabled Download ZIP is grey, and per ATS
header pills are admin only. Body text is 15px. Help is a grouped FAQ of one card per question
(`help.html`), rewritten for Flockara accounts, sending to Tailorbird, badges, Fit check, search
syntax and the work authorization filter. The Flockara kit's section spacing was tightened in
both copies (hero and section padding, hero to first section).

**Fixes.** `GET /fit` was a 500 for everyone: `matching/web.py` has its own Jinja environment and
the nav's `fk_workspace` global was never registered there; web.py now copies every global into
it. `/?next=` redirected signed in users to any URL (open redirect); it and `/login` now use
`flockara.safe_next`. `GET /login` answered 405 JSON; it redirects to the landing page. Phones
overflowed by 49px (a bare `1fr` grid track cannot shrink below the file input) and the export
bar did not wrap. The sticky header covered a third of a phone screen; it scrolls away below
860px.

**Icons and caching.** `/favicon.ico` 404ed and `/apple-touch-icon.png` redirected to sign in,
so Safari and bookmarks kept old icons after the mark changed; both are served now, and base.html
declares the ICO before the SVG. Static URLs are versioned automatically by `asset_v(name)`
(file mtime) instead of hand bumped `?v=24`, and any `?v=` URL is cached for a year, immutable.
The nav has a Tailorbird link (through Flockara sign on when the session came from Flockara).
Email signatures use the coral F tile (a table cell, so it shows with images blocked) instead of
the magnifier emoji, and body links are real anchors.

## More job sources, different words, flags (2026-09-26)

**Discovery only ever saw the start of the alphabet.** The Common Crawl URL index is sorted by
URL and discovery read the first `JOBPORTAL_DISCOVERY_LIMIT` rows of one page, from a December
2024 crawl. Every Greenhouse board in the store started with a digit or a to c; Lever a to d,
iCIMS a to c. `discovery/commoncrawl.py` now asks `showNumPages` and reads every page of every
query (a dropped page loses only that page), `JOBPORTAL_CC_INDEX=auto` takes the newest two crawls
from `collinfo.json` (`auto:N`, or pin ids), and `JOBPORTAL_DISCOVERY_LIMIT` (250,000) is only a
per host per crawl safety cap. Sizing on CC-MAIN-2026-39 alone: about 12,700 candidates not in the
store (Greenhouse 3,746, Workable 2,629, Ashby 2,261, Workday 1,954, iCIMS 1,734, SmartRecruiters
401, Lever 23). `run_discovery` re-verifies every known board, then at most
`JOBPORTAL_DISCOVERY_NEW_PER_RUN` (4,000) new ones in an order that changes daily (a hash, not the
alphabet), so the backlog spreads over a few runs. `boards_new_deferred` in the run stats says how
many are left.

**Workday is discovered, not only hand added.** A domain query on `myworkdayjobs.com` over all
pages finds tenant, datacenter and site (`_workday_token`: optional locale segment skipped,
internal sites, `wday`, robots and similar skipped). The earlier note that this "turned up
nothing usable" came from one page of an old crawl.

**Sync runs in parallel (`sync._groups`).** It took 2 h 45 min for 3,335 boards one at a time,
and discovery is about to triple the board count. One thread per shared ATS API host (so each of
those still sees one request a second, exactly as before) plus `JOBPORTAL_SYNC_TENANT_SHARDS` (12)
threads each for Workday and iCIMS, whose customers each have their own host; a Workday tenant's
sites share a host and always share a thread. Each thread has its own SQLite connection and
HttpClient; counters merge under a lock. `JOBPORTAL_SYNC_WORKERS=1` restores the sequential sweep.
Workday description fetches per board per run: `JOBPORTAL_WORKDAY_DETAIL_BUDGET` (60, was a fixed
150). `test_discovery_sync.py` proves parallel equals sequential and that no host is ever swept by
two threads at once (it fails if a shared host ATS is sharded).

**Different words for the same thing (`equivalents.py`).** One table, built from the fit
engine's `normalize._SKILL_VARIANTS` plus role words (backend / back-end / server-side, frontend,
full stack, SRE / site reliability, infosec / cybersecurity, and search-only engineer / developer /
programmer). Search: `textmatch.expand` adds equivalents inside each typed word's OR group, and two
typed words that name one thing ("machine learning") become that phrase or "ml"; quoted phrases stay
exact and exclusions are never widened. Variants that are ordinary words (go, shell, rest, spring,
express, node, git and others in `_UNSAFE`) are never added. Measured: "frontend developer" in
titles 20 to 125, "machine learning engineer" 150 to 224, "devops" 284 to 422, under 50 ms. Resume
scoring: `search.term_counts` rewrites both resume and posting to one canonical token per meaning
before counting, so "server-side" and "backend", "k8s" and "kubernetes", "amazon web services" and
"aws" are one term.

**Similar job titles by meaning (`semantic.py`, optional).** A local sentence model
(all-MiniLM-L6-v2 through `fastembed`, no API, model cached in `data/models`) embeds each distinct
open title once (`python -m job_portal semantic-index`, 53,431 titles in 5 min on three cores,
daily at 09:47 from cron for new titles; `maintenance` prunes titles nothing uses). With "Also show
similar job titles" ticked (default), a typed search also matches postings whose title is at least
`JOBPORTAL_SEMANTIC_MIN` (0.65) similar to the typed words, at most `JOBPORTAL_SEMANTIC_MAX_TITLES`
(80) titles; every filter still applies and each such result carries a "Similar title" tag
(`search.similar_only`). Whole resumes and whole descriptions were tried first and matched poorly
(the model reads 256 tokens; for a resume that is contact details). Without fastembed, without the
index, or with `JOBPORTAL_SEMANTIC=off`, search is unchanged. Adds about 220 MB to the venv and about
90 MB of memory for the title matrix and model.

**Flags mean the same thing in both apps (`flockara.flag_enabled`, `viewer_flag`).** "internal"
used to mean only the 7 day `fk_preview` cookie here, so fit chips disappeared on a new browser
even for the owner, and `pct:N` below 100 read as off. Flockara now decides: its token response
carries `flags`, the flags that are on for that identity, evaluated by the immutable identity id
(`FLOCKARA_INTERNAL_IDS`, with a verified email only as the temporary fallback). The callback stores
`fid` and `ff` in the signed session cookie, which lasts one hour, so a grant expires with it and a
flag switched off here wins at once. No email is mapped to an authorization in Job Portal. Without a
Flockara session: the preview cookie, or a Job Portal administrator for "internal"; `pct:N` with an
identity id and no grant buckets with Tailorbird's exact formula. Legacy logins are unchanged.

**Keyword relevance is not fit (2026-09-26).** The number badge reads "Keywords N" with a tooltip
saying it is keyword overlap relative to the results (closest = 100), not a verdict; the chips read
"Preliminary fit" and "Verified fit"; the sort summary, resume hint, help and landing copy say the
same. **Similar titles are gated** by the fit engine's family and level rules
(`semantic._family_ok`): same family at the floor; anything else must share a word that names the
work (not engineer, senior, intern and the like) and reach 0.78 (unrecognised title) or 0.85 (sibling
family); a different profession or a title more than one level from a typed level never counts.
Similar-only results are capped at a quarter of the page, at least 10, best ranked kept
(`search.cap_similar`). **`POST /flockara/version`** (signed like `/flockara/fit`) reports this
process's start commit, the disk commit, the fit engine version and start time for Flockara's
/admin/versions.

**Fit worker starts with the web process; health reads true (2026-09-26).** The fit engine's
worker thread (`matching/worker.py`, which also refreshes the fit index after each completed sync)
started only when someone opened the Fit check page, so after a restart the index stopped
refreshing: it sat at 23 September with 74,180 postings while the corpus reached 127,000. A startup
hook in `web.py` starts it (`JOBPORTAL_FIT_WORKER=off` to disable); the first refresh after the fix
added 69,299 postings in 90 s. `health._check_last_run` no longer calls a sync degraded when its only
failures are boards answering 404 (daily churn, covered by the boards check); any other error still
is. The open postings detail prints a rise as + (it printed +70% as -65%).

**Disk: VACUUM guard, WAL cap, 3 local backups (2026-10-18).** The Sunday `maintenance` VACUUM crashed with "database or disk is full" on a 28 GB database and left a 27 GB WAL; with the box's nightly full backup, the disk reached 91%. `cli._vacuum_if_room` now skips VACUUM with a warning unless twice the database size plus 2 GB is free, reports a failed VACUUM as exit 1, and truncates the WAL either way. `db.connect` sets `journal_size_limit` to 1 GB so a checkpoint trims the WAL back after any big write. Local backups keep the newest 3 instead of 7: the nightly full backup (`flockara-infra/backup/full_backup.sh`) already snapshots this database with the backup API and keeps 7 daily plus 4 weekly copies, pulled off-box by the owner's Mac. The leftover WAL was reclaimed by hand with `PRAGMA wal_checkpoint(TRUNCATE)` under the pipeline lock; it held no valid frames. `tests/test_maintenance_vacuum.py` (4 tests).

**Fit index refresh reads only what changed (2026-10-14).** `matching/index.refresh()` did one
`fetchall()` of every open posting with its full description. At 783k open postings (3.9 GB of
description text) the web process that runs the refresh reached 6.1 GB on a 6.9 GB box and the kernel
OOM-killed it at 10:32; the hourly `boot` brought it back at 11:00. It now reads ids and content hashes
first and full rows only for postings whose hash changed, 500 ids per query (a few thousand a day).
Live, on the full corpus with nothing changed: peak RSS 262 MB, 315 s (the scan is I/O bound).
`matching/tests/test_index_refresh.py` (5 tests, three fail against the old code) pins identical
results, batched reads, no full reads of unchanged rows, and a posting closing between the two passes.

**Listing caps are not broken sweeps (2026-09-27).** Workday and iCIMS walk at most 2,000
postings per board and SmartRecruiters 4,000 (`listing_cap` on each connector). A board bigger
than that (Lowe's lists about 12,700, Dollar Tree 23,600) used to trip the partial-sweep guard
and read `suspect_partial` every day. At the cap the sweep now holds that board's closures
(postings past the cap were not looked at) and keeps its trusted count, without flagging it;
a short list below the cap is still flagged as before. Five stale run rows that never finished
(#19, #22, #26, #61, #76) were closed with a note.

**Waiting out an open circuit; connectors report their own cap (2026-09-29).** On 2026-09-28 one
SmartRecruiters hiccup opened `api.smartrecruiters.com`'s circuit breaker at 11:07 and the
worker then failed all 76 remaining boards (s to z) in the same second. `sync.sweep_patiently`
now waits out the cooldown and retries that board once, at most `MAX_CIRCUIT_WAITS` (3) times
per worker, so a host that is really down still cannot stall a sweep. The capped listing check
now asks the connector (`listing_capped(token)`, set when list_postings walked every page):
counting against the cap missed Lowe's at 1,999 of a 2,000 walk.
