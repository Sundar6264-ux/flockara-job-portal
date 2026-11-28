"""Candidate-side job-fit assessment over Job Portal's own posting corpus.

This package is strictly additive. It never edits, migrates, or writes to the
`postings`, `boards`, `runs`, or any other pre-existing table, and it does not
touch scraping, ingestion, or the keyword search in `job_portal/search.py`.
Everything it stores lives in its own `fit_*` tables in the same SQLite file,
created idempotently by `matching.persistence.init_schema()` - not by
`schema.sql` and not by `db._ADDED_COLUMNS`, so the existing files stay
untouched.

Two deliberately separate jobs, following the reference design in
`/home/sundar/tasks-from-chatgpt-for-claude/job-fit-mvp/`:

1. Retrieval (`index`, `retrieval`) - a local SQLite FTS5 index over open
   postings finds a bounded candidate set. FTS retrieves; it never judges fit.
2. Assessment (`requirements`, `assessment`, `policy`, `validation`) - each
   retrieved posting's requirements are compared with resume evidence, one
   requirement at a time, producing an auditable requirement/evidence matrix.
   A deterministic policy function - not a model - turns validated per
   requirement statuses into one of `good_fit`, `stretch`, `not_fit`,
   `needs_clarification`.

An absent phrase in a resume is never treated as proof the candidate lacks the
experience: the per-requirement status is `not_demonstrated` (with a targeted
question) unless the resume or a candidate answer directly contradicts it.

The `rule` assessor is the only assessor: fully local, deterministic, and
free. It labels only exact or curated-synonym evidence found in described
work, keeps a skills-list mention distinct from demonstrated experience, and
anything it cannot establish from local evidence becomes `needs_clarification`
downstream - never an invented fit decision. There is no hosted-model path,
by design.
"""
