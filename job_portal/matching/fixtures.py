"""Deterministic seed data for the Playwright suite.

Retrieval and assessment both run against the live 74k-posting corpus, so the
happy-path UI test can only assert on structure, not on which verdict a real
posting gets. These fixtures give the specs a fixed resume and four crafted
postings - one that the real rule assessor + policy resolve to each of
`good_fit`, `stretch`, `needs_clarification`, `not_fit` - with nothing stubbed:
the whole pipeline (FTS retrieval, requirement extraction, evidence matching,
validation, policy) runs for real on them.

Reserved posting ids (>= 990000000) that no scraper will ever produce. Company
names are all prefixed "ZZ Fixture" so a seeded row is obvious if one is ever
left behind. `seed()` / `unseed()` write only to `fit_posting_snapshot` (the
FTS shadow follows via its triggers) and to this package's own operation
tables - never to `postings` or anything else.

Not seeded in normal operation. `python -m job_portal.matching seed-fixtures`
puts them in for a test run; `unseed-fixtures` removes them and the QA
operations that referenced them.
"""

from __future__ import annotations

import sqlite3

from ..util import utcnow
from . import persistence

RARE_TOKEN = "quorvex"          # in every fixture title, so a search for it returns only fixtures
FIXTURE_ID_FLOOR = 990000000
UNINDEXED_ID = 990009999        # deliberately never seeded - used to exercise the failure state

FIXTURE_RESUME = """Dana Okafor
Senior Backend Engineer

Summary
Backend engineer with 9 years building and operating production services in regulated fintech.

Experience

Staff Engineer, Meridian Payments (2020 to 2025)
Built and operated production REST APIs in Python and Django serving millions of requests per day.
Led the technical design of a payments ledger platform and its migration to event sourcing.
Managed PostgreSQL databases powering the core ledger, including partitioning and read replicas.
Ran services on AWS provisioned with Terraform, and owned the team on-call rotation.
Mentored two junior engineers through to mid-level.

Software Engineer, Coeus Analytics (2016 to 2020)
Built ETL pipelines in Python moving data into a Redshift warehouse.
Automated deployments with CI/CD pipelines and infrastructure as code.

Skills: Kafka, Airflow, dbt, Snowflake, Looker, Tableau, Bash

Certifications
My PMP certification expired in 2019 and is no longer active.

Education
B.S. Computer Science, State University
"""

# Each: posting_id, expected_verdict (documentation only), title, company_name,
# description_text. The description is written so the real rule assessor +
# policy land on expected_verdict against FIXTURE_RESUME.
FIXTURES = [
    {
        "posting_id": FIXTURE_ID_FLOOR + 1,
        "expected_verdict": "good_fit",
        "title": f"Backend Engineer ({RARE_TOKEN} fixture)",
        "company_name": "ZZ Fixture Northwind Systems",
        "description_text": (
            "About the role\n"
            "You will join the core services team building our payments platform.\n\n"
            "Requirements\n"
            "Experience with Python and Django is required.\n"
            "Must have experience with PostgreSQL.\n"
            "Experience building and operating REST APIs is required.\n\n"
            "Preferred qualifications\n"
            "Familiarity with Kafka is a plus.\n"
        ),
    },
    {
        "posting_id": FIXTURE_ID_FLOOR + 2,
        "expected_verdict": "stretch",
        "title": f"Streaming Data Engineer ({RARE_TOKEN} fixture)",
        "company_name": "ZZ Fixture Cindershore Data",
        # The resume lists Kafka under Skills but never describes work with it,
        # so the baseline marks it transferable, not supported -> stretch.
        "description_text": (
            "Requirements\n"
            "Deep Kafka expertise is required.\n"
        ),
    },
    {
        "posting_id": FIXTURE_ID_FLOOR + 3,
        "expected_verdict": "needs_clarification",
        "title": f"Platform Engineer ({RARE_TOKEN} fixture)",
        "company_name": "ZZ Fixture Borealis Compute",
        "description_text": (
            "Requirements\n"
            "Five years of experience with Rust is required.\n"
            "Hands-on experience with Kubernetes and Helm is required.\n"
        ),
    },
    {
        "posting_id": FIXTURE_ID_FLOOR + 4,
        "expected_verdict": "not_fit",
        "title": f"Compliance Engineer ({RARE_TOKEN} fixture)",
        "company_name": "ZZ Fixture Ironclad Regulatory",
        "description_text": (
            "Requirements\n"
            "You must currently hold an active PMP certification, and this requirement is non-negotiable.\n"
        ),
    },
]


def seed(conn: sqlite3.Connection) -> int:
    persistence.init_schema(conn)
    now = utcnow()
    for f in FIXTURES:
        persistence.snapshot_upsert(conn, {
            "posting_id": f["posting_id"],
            "content_hash": "fixture-" + str(f["posting_id"]),
            "title": f["title"],
            "company_name": f["company_name"],
            "locations": '["Remote"]',
            "workplace_type": "remote",
            "employment_type": "FullTime",
            "apply_url": "https://example.invalid/apply",
            "canonical_url": "https://example.invalid/job",
            "posted_at": now,
            "source_ats": "fixture",
            "indexed_at": now,
        })
        persistence.fts_upsert(conn, f["posting_id"], f["title"], f["company_name"], f["description_text"])
    conn.commit()
    return len(FIXTURES)


def unseed(conn: sqlite3.Connection, owner_slug: str | None = None) -> dict:
    ids = [f["posting_id"] for f in FIXTURES]
    marks = ",".join("?" for _ in ids)
    ops = conn.execute(
        f"DELETE FROM fit_operations WHERE posting_id IN ({marks})", tuple(ids)
    ).rowcount
    if owner_slug:
        ops += conn.execute(
            "DELETE FROM fit_operations WHERE owner_slug = ?", (owner_slug,)
        ).rowcount
        conn.execute("DELETE FROM fit_clarification_answers WHERE owner_slug = ?", (owner_slug,))
    persistence.snapshot_delete(conn, ids)
    # Test teardown: the assessment cache is derived data and small, so wipe it
    # rather than track which keys came from a fixture run.
    conn.execute("DELETE FROM fit_assessment_cache")
    conn.commit()
    return {"snapshots_removed": len(ids), "operations_removed": ops}
