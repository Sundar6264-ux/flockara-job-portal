# job_portal/matching - candidate-side job-fit assessment

Additive feature. It adds `/fit` routes, `fit_*` tables, a background worker, and
static/template files. It changes **nothing** in scraping, posting ingestion,
`sync`, or the `/jobs` keyword search (`job_portal/search.py`). The only edits to
pre-existing files are: two lines in `web.py` (`include_router`), one nav link in
`_nav.html`, and an empty `{% block head %}` in `base.html`.

**Fully local and free. There is no hosted-model path** - retrieval is SQLite
FTS5, assessment is deterministic rules. Anything the rules cannot establish
from local resume evidence returns `needs_clarification`, never an invented fit
decision.

## What it does

1. **Retrieval** (`index.py`, `retrieval.py`) - a local FTS5 index
   (`fit_posting_snapshot` metadata + a standalone `fit_posting_fts`) over open
   postings. `postings` is only ever read. BM25 rank is not a fit score.
2. **Requirement extraction** (`requirements.py`) - deterministic, line- and
   cue-based, so it reads normal prose JDs, not only "Requirements:" sections.
   Per requirement it also parses: **OR-alternatives** ("Python or Java", "AWS,
   Azure, or GCP", "degree or equivalent experience"), a **years** minimum, a
   named **credential**, a **degree** ask, and a **location/onsite** constraint.
3. **Evidence assessment** (`assessment.py`) - `supported` only for a
   discriminating term found in described work; `transferable` for a term only
   in a skills list (or bridged by a curated exact synonym); `not_demonstrated`
   otherwise, always with a targeted question and never treated as proof of
   absence; `contradicted` only for an explicitly expired mandatory credential
   or a resume that explicitly rules out a stated onsite requirement. Generic
   filler ("production", "pipeline", "platform", ...) is stripped before
   matching so it cannot establish an unrelated requirement. An OR-group is met
   if any branch is; a stated years minimum is only met when the duration is
   also shown in the resume.
4. **Policy** (`policy.py`) - a deterministic function turns the *validated*
   matrix into `good_fit` / `stretch` / `not_fit` / `needs_clarification`. A
   blocking requirement that is only `transferable` **and** carries an open
   question stays `needs_clarification` (an answer could still change it).
5. **Validation** (`validation.py`) - runs before any verdict: ids contiguous,
   one assessment per requirement, every cited resume span present in the
   assessed text, favourable/contradicting statuses must cite evidence. A
   payload that fails yields a *failed* operation, never a verdict.
6. **Background + caching** (`worker.py`, `persistence.py`) - one daemon thread
   drains `fit_operations`; results cached by
   `(resume_version, posting_content_hash, versions)`. Changing the resume or
   the posting text makes prior results stale. Clarification answers are stored
   separately and folded into a new version, never overwriting the resume.

### Index refresh

The worker does **not** build the index on startup and has no wall-clock timer.
It refreshes only when a Job Portal `sync` has completed since the last build
(checked on a 5-minute idle throttle via the `runs` table), on the admin
"Rebuild" button, or via the CLI. The refresh runs on its own short-lived
thread with its own connection, so it never blocks assessment. A fresh install
with an empty index logs a warning until the next successful sync or a manual
`build-index`.

**The auto-refresh trigger was permanently False for 9 days (found and
fixed 2026-09-16, live user report).** `persistence.sync_completed_since()`
required `ok = 1` on the triggering sync run - zero board failures across
the whole sweep, the same unachievable bar `health.py`'s `_check_sync`
used to require (fixed the same day - see `docs/DEVELOPMENT.md`'s "Health checks"
section for the full writeup of that bug and why "a few permanently dead
boards" is normal, not a failure). No `ok = 1` full sweep had finished
since 2026-09-07, so this trigger silently never fired again despite sync
completing daily. Confirmed against the live database before the fix: 36
thousand-plus currently-open postings (roughly half the open corpus) had
never been indexed, and thousands of indexed snapshot rows pointed at
postings that had since closed. Fixed the same way: count any completed
full sweep (`boards_total >= SYNC_FULL_SWEEP_MIN_BOARDS`, imported from
`health.py` so the two checks can't drift apart again) regardless of
`ok`. `job_portal/matching/tests/test_persistence.py` (new, 4 cases)
covers the exact scenario plus the single-board-debug-run exclusion; 3 of
4 confirmed to fail against the pre-fix code. Live: a manual `build-index`
run immediately after the fix added 36,376 previously-invisible postings
and removed 39,443 stale ones; `fit_index_meta.last_build` now tracks
real syncs correctly going forward.

## Shared fit intelligence with Flockara (2026-09-21)

This package is now the canonical fit engine for both apps. Nothing about the
rules changed (`assessment.ALIASES` moved to `normalize.py` with identical
contents, so no version bump and every evaluation gate still passes). Added:

- `normalize.py` - the one deterministic normalization layer: exact single
  token equivalents (the assessor's table), a wider skill vocabulary, title
  families, seniority terms.
- `profile.py` - the canonical candidate profile, built from the structured
  resume JSON Tailorbird already stores (never a second parser, never a model).
  `explicit` fields are copied as written; every `inferred` field carries its
  basis. `profile_text()` renders the same JSON for the assessor.
- `canonical.py` - the stable, versioned canonical fit shape (`to_canonical`),
  a synchronous cached `assess()` over the same `fit_assessment_cache`, and
  `apply_ai_overrides()`: an AI review may only change statuses with verbatim
  resume quotes, never touches hard blockers, and the verdict is re-decided by
  `policy.decide` after `validation.validate_payload`.
- `bridge.py` - the signed `POST /flockara/fit` handler Flockara pulls from, the
  inline top N check for search results, and `fit_ai_enrichment`, the display
  copy of Flockara's AI review (written by the `fit_enrichment` back channel
  action).

No model is ever called from Job Portal. The AI review, its eligibility rules,
cache and billing live in Tailorbird: see
`/home/sundar/tailorbird-web/docs/fit-intelligence.md`.

## Fit engine v2 (2026-09-22)

What `bridge.fit_request`, search chips, the drawer and, since 2026-09-23, the
`/fit` tab use. The v1 assessor (`assessment.py`, `policy.py`) now backs only
`evaluate` and the operations assessed before that date, which still render.

- `classify.py` - what each job line is (hard eligibility, required or
  preferred skill, experience, responsibility, company copy, benefit, work
  authorization, location, education, credential, unknown) and
  `years_required()`, which reads a years minimum only in an explicit
  experience context. Licences, certifications and registrations a candidate
  must hold are credentials; a driver's licence is eligibility.
- `evidence.py` - the numbered evidence index of a resume (roles R, work W,
  skills S, education D, certifications C, summary U, preferences P) and the
  distinctive evidence rules in `match()`. Word rarity comes from
  `corpus/token_df.json` (rebuild: `build-token-df`); keep it out of any
  `data/` directory, which `.gitignore` excludes.
- `families.py` - job families and groups, compatibility, seniority levels.
- `engine_v2.py` - `assess()` (preliminary), `decide()` (the one verdict
  function), `merge_verification()` (validates a verifier's corrections and
  recomputes), `to_canonical()`, the hard and soft conflict sets, and the
  cached `assess_cached()`. `ENGINE_VERSION` is part of every cache key; bump
  it with any rule change.
- `rerank.py` - fit aware ranking of search results (family, seniority, work
  authorization, remote), applied when the flag is on and sorting by relevance.
- `evaluation_v2.py` and `eval_data/fit_v2/dataset.json` - the labelled set
  and release gates (`evaluate-v2`). Labels are marked pending human review.
- `questions.py` - the Fit check tab's clarification questions, written locally
  from a fit's unsettled blocking requirements (v1 produced these in
  `policy.decide`; v2 keeps wording out of the verdict rules).

### Resume driven retrieval (2026-09-24)

`Filters.resume_match` carries an FTS expression built from the person's own
resume (`resume_match_expr`, from `evidence.skills_in` and `evidence.distinctive`,
capped at `RESUME_QUERY_TERMS`). It runs inside the same query as every other
filter, so country and date narrow first and the scoring cap lands on postings
that actually share something with the resume. `web._render_results` uses it only
when the person typed no keywords: with keywords, their words decide what matches
and the resume only ranks them.

Measured on the live store (soma-master, US, last 30 days): the candidate pool
went from the newest 8,000 to the 2,378 that share resume terms, strong matches
rose from 17 to 35, and scoring time fell from 7.9s to 2.9s. Before this a good
match that was a few weeks old, or that used different words, could not appear.

### Reviewing the evaluation labels (`review.py`)

The labels were written by the engine's author, which makes every gate number
self graded. `python -m job_portal.matching review-labels --reviewer NAME` walks
the pairs one at a time, showing the candidate, the posting and what the engine
says, and records who decided what and when. `evaluate-v2` then prints the review
status and, once any pair is reviewed, the gate numbers over reviewed pairs alone.

### The Fit check tab on v2 (2026-09-23)

`worker._assess` runs `engine_v2.assess` + `to_canonical`, checks that every
quoted piece of evidence is really in the resume, attaches questions
(`questions.annotate`) and caches under the v2 versions. `service.operation_view`
returns `engine: "v2"` with the `final` block and a v2 matrix; a row written by
v1 keeps `engine: "v1"` and its old matrix, so history stays readable. The tab
shows a pair already checked in depth (`fit_ai_enrichment`, keyed by the evidence
index version and the posting version) as checked, and "Check this one in depth"
offers that pair to Flockara with trigger `detail`, the same path, cap and cache
as the job drawer. Clarification answers are still folded into a fresh operation
without ever changing the stored resume.

## CLI

    python -m job_portal.matching build-index         # first build / manual rebuild
    python -m job_portal.matching refresh-index
    python -m job_portal.matching search   --resume CV.txt [--keywords "..."] [--limit 20]
    python -m job_portal.matching assess   --resume CV.txt --posting-id 12345
    python -m job_portal.matching evaluate [--json]
    python -m job_portal.matching evaluate-v2 [--json]  # engine v2 release gates
    python -m job_portal.matching build-token-df [--out PATH]   # rebuild corpus/token_df.json (reads postings only)
    python -m job_portal.matching review-labels --reviewer NAME # human review of the evaluation labels
    python -m job_portal.matching review-labels --list          # what is still unreviewed
    python -m job_portal.matching test               # the backend unittest suite
    python -m job_portal.matching seed-fixtures       # for the Playwright suite
    python -m job_portal.matching unseed-fixtures [--owner qa-playwright]
    python -m job_portal.matching prune-cache [--days 30]

Cron: add `refresh-index` after the daily `sync` line if you want the index
fresher than the worker's own post-sync check.

## Tests

- **Backend**: `python -m job_portal.matching test` (stdlib `unittest`, no
  dependency) - requirement extraction, alternatives, constraint parsing,
  evidence validation, the verdict policy, rare skills, seniority (documents the
  known non-inference gap), certifications, and generic-term false positives.
- **Evaluation**: `python -m job_portal.matching evaluate` - a 25-pair synthetic
  held-out set (`eval_data/labeled_pairs.jsonl`): verdict agreement, good_fit
  precision, false-rejection rate, citation validity, verdict stability,
  retrieval recall@200 (fixtures only), latency, and correctness invariants
  (injection resistance, missing != absence, keyword-stuffing cannot reach
  good_fit, OR-groups, years-not-assumed, generic-term guard, location
  constraint handling, expired credential -> not_fit). Prints provisional
  engineering gates. **Not** a real-world accuracy claim - see the caveats it
  prints. In particular, a deterministic parser still returns
  `needs_clarification` on many real, loosely-structured JDs; that is the
  accepted trade for never inventing a verdict.
- **Playwright**: `flockara-ui-tests/tests_app/job-portal/fit.spec.js` (seed
  fixtures first). Covers assessment progress -> verdict + evidence matrix,
  cache/dedupe re-open, a not_fit render, stale invalidation after a resume
  change, the clarification flow changing the verdict, and error states.

## Bugs found and fixed

**`_ALT_CONTEXT_RE` matched "or" with no word boundary (fixed 2026-09-11,
found by a live QA audit).** The alternative-phrase regex in
`requirements.py` looked for a bare `or`/`/` between two capture groups.
The left group is greedy, so on a phrase like "experience as Python for
building scalable systems" it first grabbed all of "as Python for", found
no "or"/"/" immediately after (the next text is " building", not "or"),
and backtracked - not word by word, but one character at a time through
its own trailing quantifier. That walked straight into the "or" already
sitting inside "for", stopping at `"as Python f" | "or" | "building
scalable systems"` and surfacing exactly the truncated fragments a real
audit caught in production ("Responsible f", "as Python f", "or MATLAB
f"). The same unbounded match also fired on any word simply *ending* in
"or" followed by whitespace with no real alternative in the sentence at
all - "Senior Python Developer" alone extracted a spurious `["Seni",
"Python Developer"]` pair. Fixed by requiring `\bor\b` (a real word
boundary on both sides) instead of a bare `or` - "/" already had an
implicit boundary since it's a non-word character. Regression tests added:
`test_or_inside_for_does_not_truncate_the_alternative`,
`test_word_ending_in_or_is_not_mistaken_for_the_connector`. Verified: the
full 38-test backend suite and the 25-pair evaluation harness (all release
gates) both still pass.

**`evidence_for()`'s stoplists were too narrow (fixed 2026-09-11, same
audit).** A single shared token was enough to mark a whole requirement
`supported`/`transferable`, and several genuinely common words weren't
being filtered on either side of the comparison: a work-authorization
requirement ("...to work in the United States") was satisfied by a resume
mentioning "states" in an unrelated sentence; an EEO/legal disclaimer
requirement was satisfied via the shared token "where"; a general-purpose
programming requirement was satisfied via the alternative token "one";
security/data requirements were satisfied via "building"/"record"/
"processing". `textutil.py`'s `STOPWORDS` gained `where`/`one`/`first`/
`other`/`use`/`own` (pure grammar/function words, filtered on both the
requirement and resume side before either is tokenized, so the fix covers
every caller). `assessment.py`'s `_GENERIC` gained `building`/`record`/
`processing` (the same kind of gerund/domain filler `developing`/
`engineering`/`designing`/`process`/`processes` already covered here - the
`processing` gap was a plain stemming miss) and `states`/`united` (real
English words, but never the load-bearing term of an actual requirement,
so removed from the requirement side only - a resume can still freely
contain either word). Six regression tests added to
`GenericTermFalsePositives`, each verified to fail against the pre-fix
code and pass against the fix. Verified: the full 44-test backend suite
and the 25-pair evaluation harness (all release gates) both still pass.
See `docs/DEVELOPMENT.md`'s "Fit scoring" section for the parallel fix in the main
keyword search (`search.py` has its own, separate stopword list and a
double-counted-bigram fix from the same audit).

**`_SECTION_HEADER` didn't recognize "REQUIRED QUALIFICATIONS"/"Minimum
requirements" (fixed 2026-09-11, same audit).** Every other qualifications
heading variant was listed (`qualifications`, `basic qualifications`,
`preferred qualifications`, `minimum qualifications`) but these two
weren't, so the line never got consumed as a section header - it fell
through to the requirement-cue check below, where `_REQUIRED_CUE`'s bare
`required`/`requirements` alternative fired on the heading text itself,
turning "REQUIRED QUALIFICATIONS" into its own spurious
`explicit_required` requirement (and, downstream, a clarification question
about a heading that isn't a requirement at all). Added both to
`_SECTION_HEADER`'s alternation. Two regression tests added to
`RequirementExtraction`, both confirmed to fail against the pre-fix code.
Verified: the full 46-test backend suite and the 25-pair evaluation
harness (all release gates) both still pass.

**Pay lines, headings and boilerplate were extracted as requirements
(fixed 2026-09-20, audit item 5).** The earlier heading fix only covered a
fixed list of exact headings; everything else that merely *contained* a
requirement cue was still turned into a requirement, and `explicit_required`
blocks a verdict. Measured over 2,000 real open postings (14,242 extracted
requirements), three classes of non-requirements leaked: **pay and perk
lines** (`$5,000 Sign On Bonus` matched the `bonus` preferred cue, `Minimum
pay` the `minimum` cue, `Workflex: Enjoy 25 days ... your preferred global
location` the `preferred` cue, `Minimum 3 weeks PTO`); **headings** that
contain cue words (`Basic Requirements:`, `Preferred Requirements:`,
`Additional Job Requirements`, `What you will be doing`, `Essential
Functions/Skills`), each becoming its own unassessable statement; and
**responsibility prose** labelled `explicit_required` only because it used the
word "requirements" as an object ("Translating business requirements into
configuration"). Plus equal opportunity and scam warning boilerplate.

What changed in `requirements.py`: `_heading_section()` recognises a heading
generally (a short colon terminated line, or a short unpunctuated line ending
in a heading noun such as requirements, responsibilities, functions,
competencies) instead of only the fixed list, and returns the section it opens:
`required`, `preferred` (also "We'd also love it if you have:"),
`responsibility` (new; its lines become `core_responsibility`) or `ignore`
(benefits, compensation, company blurbs; skipped until the next heading or
blank line). `_NON_REQUIREMENT_LINE` drops pay and perk lines and boilerplate,
kept deliberately narrow because "experience with compensation analysis" is a
real HR requirement, and a dollar figure only removes a line that has no other
requirement cue ("20+ years ... projects valued at $100M" stays). A line with
a binding word ("must", "required to") is never dropped by these filters.
`_REQUIRED_CUE` no longer treats a bare "requirements" as a cue (only an inline
`Requirements:` label at the start of a line, or "this role requires"), `bonus`
now needs "bonus points" or "a bonus", and `experience on` / `exposure to` became
soft cues so two real asks that used to be caught only by the word
"requirements" are still caught. `RULE_ASSESSOR_VERSION` went to 2: cached fit
results are keyed by it, and without the bump users would keep seeing the old
bogus requirements until each posting changed.

Measured before and after on the same 2,000 postings: known leak lines
163 to about 8 (the rest are prose sentences that merely open with a heading
phrase), 14,242 to 12,591 requirements, 243 responsibility lines moved from
`explicit_required` to `core_responsibility`. On 300 real engineering postings
with the real resume, 6 of 300 verdicts moved: 5 improved (3 needs_clarification
to good_fit, 2 to stretch) and 1 went from stretch to needs_clarification because
a real "exposure to AI/ML" ask is now correctly assessed. Postings that yield
only the "cannot parse" placeholder rose from 251 to 264 of 2,000, the honest
outcome for text that only ever matched on a bogus cue. 13 regression tests in
`NonRequirementLines`, all confirmed to fail against the pre-fix code; the full
matching suite (63 tests), the main suite (57) and the 25-pair evaluation
harness (all release gates) pass.

**Heading leaks and degree levels (fixed 2026-09-21, RULE_ASSESSOR_VERSION 3).**
Short question headings ("WHAT DO WE EXPECT FROM YOU?"), bare cue headings ("YOU
SHOULD HAVE", "You bring:") and short all caps headings (commas only with a
heading noun, an ending ellipsis allowed) no longer become requirements; the lines
under them keep their section. Measured on 2,000 real postings: heading-like
requirements 124 to 13, 174 lines removed, every one reviewed was a heading.
Degrees are now levelled (`degrees.py`: high school < associate < bachelor <
master < doctorate): a held degree meets an ask only at or above the lowest level
the ask accepts, a named field must match (or becomes a question when the ask
says "or related"), and short forms like "MS" only count with degree context so
"MS Office" or "Scrum Master" never read as a master's. Also: `textutil.sentences`
and `token_set` are memoized (pure functions): about 63 ms to 11 ms a pair on a
long real resume, results identical.

