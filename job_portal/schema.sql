-- job-portal storage schema. Applied idempotently on every run by db.init_db().
-- SQLite in WAL mode; one file, transactional upserts, safe to `.backup` live.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- One row per verified ATS job board. Rows are never deleted - a board going
-- quiet is normal and its history matters; it gets active = 0 instead.
CREATE TABLE IF NOT EXISTS boards (
    id                   INTEGER PRIMARY KEY,
    ats                  TEXT    NOT NULL,          -- greenhouse | lever | ashby | ...
    token                TEXT    NOT NULL,          -- board slug in the API URL
    canonical_url        TEXT,                      -- human-facing board URL
    company_name         TEXT,                      -- best-effort display name
    discovered_via       TEXT,                      -- commoncrawl | manual | network:<name>
    active               INTEGER NOT NULL DEFAULT 1,
    job_count            INTEGER,                   -- postings at last TRUSTED sweep (a partial sweep does not lower it)
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    first_verified_at    TEXT,                      -- ISO-8601 UTC
    last_verified_at     TEXT,
    last_success_at      TEXT,
    created_at           TEXT    NOT NULL,
    -- Partial-sweep quarantine (see sync.py). A sweep that returns far fewer
    -- postings than this board's trusted count is treated as a truncated
    -- response, not a mass closure: its postings are still upserted, but
    -- close_missing is held back and the board is flagged here until a later
    -- sweep confirms the drop is real.
    sweep_status         TEXT,                      -- NULL/'ok' normal; 'suspect_partial' = closures held this board
    sweep_status_reason  TEXT,                      -- human-readable why
    sweep_status_at      TEXT,                      -- when sweep_status was last set
    last_observed_count  INTEGER,                   -- postings seen on the last sweep, trusted or not
    -- What kind of failure the immediately-preceding sweep hit, if any (see
    -- sync.py). NULL/'other' failures never close anything on their own - only
    -- two CONSECUTIVE 'not_found' sweeps (the board's own endpoint answering
    -- 404, not a single posting) are trusted to mean the company removed or
    -- renamed its careers page, at which point its postings are closed
    -- immediately instead of sitting open with dead apply links until the
    -- retention purge eventually catches them a week later. Reset to NULL by
    -- any successful sweep.
    last_failure_kind    TEXT,
    UNIQUE (ats, token)
);
CREATE INDEX IF NOT EXISTS idx_boards_active ON boards(active, ats);

-- Normalized postings across every source ATS. This row shape is the
-- integration contract other apps read against - add columns, never repurpose.
CREATE TABLE IF NOT EXISTS postings (
    id               INTEGER PRIMARY KEY,
    source_ats       TEXT    NOT NULL,
    board_token      TEXT    NOT NULL,
    external_id      TEXT    NOT NULL,              -- the ATS's own posting id
    title            TEXT,
    company_name     TEXT,
    locations        TEXT,                          -- JSON array of strings
    countries        TEXT,                          -- JSON array, inferred from locations - see geo.py
    work_auth        INTEGER,                       -- bitmask read from the description - see workauth.py
    remote           INTEGER,                       -- 1 only for fully remote; 0 = not; NULL = unknown
    workplace_type   TEXT,                          -- remote | hybrid | onsite | NULL
    team             TEXT,
    department       TEXT,
    employment_type  TEXT,
    description_html TEXT,
    description_text TEXT,
    compensation     TEXT,                          -- free text or JSON blob
    comp_min         INTEGER,                       -- parsed annual low, whole units
    comp_max         INTEGER,                       -- parsed annual high
    comp_currency    TEXT,                          -- symbol/code as published
    apply_url        TEXT,
    canonical_url    TEXT,
    posted_at        TEXT,                          -- from the ATS when available
    updated_at       TEXT,                          -- from the ATS when available
    first_seen_at    TEXT    NOT NULL,
    last_seen_at     TEXT    NOT NULL,
    content_hash     TEXT    NOT NULL,              -- hash of the normalized fields
    dedupe_fingerprint TEXT,                        -- see models.JobPosting.dedupe_fingerprint;
                                                     -- groups location/requisition variants of one
                                                     -- job for search.py's ranking-time dedup
    status           TEXT    NOT NULL DEFAULT 'open',  -- open | closed
    closed_at        TEXT,
    raw_json         BLOB,                          -- zlib(json) of the source record; see models.decode_raw
    UNIQUE (source_ats, board_token, external_id)
);
CREATE INDEX IF NOT EXISTS idx_postings_status ON postings(status);
CREATE INDEX IF NOT EXISTS idx_postings_board  ON postings(source_ats, board_token);
CREATE INDEX IF NOT EXISTS idx_postings_seen   ON postings(last_seen_at);
-- dashboard read paths: newest-first within the open set, and retention sweeps.
CREATE INDEX IF NOT EXISTS idx_postings_posted  ON postings(status, posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_postings_closed  ON postings(status, closed_at);
CREATE INDEX IF NOT EXISTS idx_postings_company ON postings(company_name);
CREATE INDEX IF NOT EXISTS idx_postings_comp    ON postings(status, comp_max);
CREATE INDEX IF NOT EXISTS idx_postings_dedupe  ON postings(status, dedupe_fingerprint);
-- Covers every column search() ranks on and facet_counts()/country_options()
-- read, so a broad browse never loads full rows (descriptions and raw JSON make
-- the table about 10 GB). Added 2026-09-29 when those queries reached 40 seconds.
CREATE INDEX IF NOT EXISTS idx_postings_browse ON postings(status, dedupe_fingerprint, posted_at, first_seen_at,
    source_ats, comp_max, workplace_type, company_name, work_auth, employment_type, title, countries);
-- The same idea for keyword searches, which find their postings by id (the full
-- text index hands back rowids) rather than by status: led by id, so each match is
-- read from this index instead of a full row. countries and dedupe_fingerprint
-- sit after the description and raw JSON in the table, so a keyword search with a
-- country filter used to walk every match's description first: 4 to 12 seconds
-- for a common word on a cold cache. Added 2026-10-01; db.init_db analyzes it.
CREATE INDEX IF NOT EXISTS idx_postings_lookup ON postings(id, status, countries, dedupe_fingerprint, posted_at,
    first_seen_at, comp_min, comp_max, workplace_type, company_name, title, employment_type, department, team,
    locations, source_ats, work_auth);

-- Append-only log of content changes to a posting that stayed live.
CREATE TABLE IF NOT EXISTS posting_revisions (
    id             INTEGER PRIMARY KEY,
    posting_id     INTEGER NOT NULL REFERENCES postings(id) ON DELETE CASCADE,
    content_hash   TEXT    NOT NULL,
    changed_fields TEXT,                            -- JSON array of field names
    observed_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_posting ON posting_revisions(posting_id);

-- One row per discover/sync invocation - the queryable operational history.
CREATE TABLE IF NOT EXISTS runs (
    id               INTEGER PRIMARY KEY,
    kind             TEXT    NOT NULL,              -- discover | sync
    started_at       TEXT    NOT NULL,
    finished_at      TEXT,
    ok               INTEGER,                       -- 1 clean, 0 failed/partial
    boards_total     INTEGER DEFAULT 0,
    boards_ok        INTEGER DEFAULT 0,
    boards_failed    INTEGER DEFAULT 0,
    postings_seen    INTEGER DEFAULT 0,
    postings_new     INTEGER DEFAULT 0,
    postings_changed INTEGER DEFAULT 0,
    postings_closed  INTEGER DEFAULT 0,
    postings_open    INTEGER,                        -- total open postings when this run finished; the rolling baseline health.py compares against
    notes            TEXT                           -- JSON: {params, errors[]}
);
CREATE INDEX IF NOT EXISTS idx_runs_kind ON runs(kind, started_at);

-- Dashboard accounts. Small on purpose - this is a personal tool, not a
-- multi-tenant product. Passwords are scrypt-hashed with a per-account salt;
-- the plaintext is shown once at creation and never stored.
CREATE TABLE IF NOT EXISTS users (
    id                INTEGER PRIMARY KEY,
    slug              TEXT    NOT NULL UNIQUE,   -- stable id carried in the session cookie
    username          TEXT    NOT NULL,
    email             TEXT    NOT NULL DEFAULT '',
    label             TEXT    NOT NULL,          -- display name
    salt_b64          TEXT    NOT NULL,
    password_hash_b64 TEXT    NOT NULL,
    is_admin          INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL,
    last_login_at     TEXT,
    -- Bumped on every password change/reset. The session cookie carries the
    -- value it was issued at; a mismatch on the next request invalidates the
    -- session, so a reset logs every other device out.
    auth_version      INTEGER NOT NULL DEFAULT 0,
    -- Flockara unified identity (2026-09-20). See flockara.py.
    flockara_managed    INTEGER NOT NULL DEFAULT 0,
    flockara_sso_epoch  INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(LOWER(username));

-- One-time links for setting a password: new-account setup and admin-triggered
-- reset. Only the SHA-256 of the token is stored, never the token itself.
-- Single-use (used_at) and short-lived (expires_at). This is what replaced
-- putting a generated password in a redirect URL and a plaintext email.
CREATE TABLE IF NOT EXISTS setup_tokens (
    id          INTEGER PRIMARY KEY,
    user_slug   TEXT    NOT NULL REFERENCES users(slug) ON DELETE CASCADE,
    token_hash  TEXT    NOT NULL UNIQUE,
    purpose     TEXT    NOT NULL,               -- 'setup' | 'reset'
    created_at  TEXT    NOT NULL,
    expires_at  TEXT    NOT NULL,
    used_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_setup_tokens_user ON setup_tokens(user_slug);

-- Self-serve signup requests, pending admin approval. A row here never becomes
-- a live account by itself - approve() is what actually inserts into users,
-- same two-step shape as tailorbird-web's account_requests.
CREATE TABLE IF NOT EXISTS account_requests (
    id            INTEGER PRIMARY KEY,
    username      TEXT    NOT NULL,
    email         TEXT    NOT NULL,
    label         TEXT    NOT NULL,
    note          TEXT    NOT NULL DEFAULT '',
    status        TEXT    NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
    created_at    TEXT    NOT NULL,
    reviewed_at   TEXT,
    reviewed_by   TEXT
);
CREATE INDEX IF NOT EXISTS idx_account_requests_status ON account_requests(status, created_at);

-- Per-user "already downloaded" marks. Not an application tracker - real
-- application status is tracked elsewhere - this is purely "have I already
-- pulled this job into a ZIP", so someone re-running a search doesn't have to
-- remember which roles they already grabbed. Set automatically by /export,
-- and toggle-able by hand for the cases that don't cover (grabbed a JD outside
-- the tool, or just want to hide/unhide one). Private per user by construction
-- - two users marking the same posting get two independent rows.
CREATE TABLE IF NOT EXISTS downloads (
    id            INTEGER PRIMARY KEY,
    user_slug     TEXT    NOT NULL REFERENCES users(slug)    ON DELETE CASCADE,
    posting_id    INTEGER NOT NULL REFERENCES postings(id)   ON DELETE CASCADE,
    downloaded_at TEXT    NOT NULL,
    UNIQUE (user_slug, posting_id)
);
CREATE INDEX IF NOT EXISTS idx_downloads_user ON downloads(user_slug, downloaded_at DESC);

-- Conditional-request cache: ETag / Last-Modified per URL so re-sweeps of an
-- unchanged board cost a 304 instead of a full payload.
CREATE TABLE IF NOT EXISTS http_cache (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT,
    body          BLOB,          -- zlib-compressed response body (see http._unpack)
    fetched_at    TEXT NOT NULL
);


-- Flockara account linking: single use, 60 second authorization codes issued
-- after someone types the password of a Job Portal account, redeemed by
-- flockara.com's back channel with a PKCE verifier. Only hashes are stored.
CREATE TABLE IF NOT EXISTS flockara_link_code (
    code_hash    TEXT PRIMARY KEY,
    user_slug    TEXT NOT NULL,
    challenge    TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT
);


-- What became of a job the person sent to Tailorbird through Flockara. Written when the
-- hand-off is accepted and updated by Flockara over the signed back channel.
CREATE TABLE IF NOT EXISTS job_flockara_status (
    user_slug  TEXT    NOT NULL REFERENCES users(slug) ON DELETE CASCADE,
    posting_id INTEGER NOT NULL,
    status     TEXT    NOT NULL,     -- sent | queued | tailoring | ready | failed | applied
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (user_slug, posting_id)
);
