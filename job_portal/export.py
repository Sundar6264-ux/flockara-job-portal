"""Bundle selected postings into a downloadable ZIP.

Layout, as specified:

  <count>_<YYYY-MM-DD>_<candidate>.zip
    Acme_Senior_Backend_Engineer.txt      one file per job
    Globex_Staff_Data_Scientist.txt
    APPLY_LINKS.txt                       every apply URL in one place
    manifest.csv                          the same, machine-readable

Each job file starts with a header block carrying the apply link, so a single
file is self-sufficient if it gets separated from the bundle - and the two
index files make the whole set easy to work through in order.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import zipfile
from datetime import datetime, timezone

MAX_SELECTION = 500
_UNSAFE = re.compile(r"[^A-Za-z0-9]+")


def _slug(value: str | None, fallback: str = "unknown", limit: int = 60) -> str:
    """Filesystem- and zip-safe. Windows chokes on most punctuation and every
    OS chokes on path separators, so everything non-alphanumeric collapses to
    a single underscore."""
    cleaned = _UNSAFE.sub("_", (value or "").strip()).strip("_")
    return (cleaned[:limit].rstrip("_") or fallback)


def bundle_name(count: int, candidate: str) -> str:
    # Local date, not UTC: this string is read by a person looking at their own
    # downloads folder, and "today" should mean their today. Everything stored
    # in the database stays UTC.
    date = datetime.now().strftime("%Y-%m-%d")
    return f"{count}_{date}_{_slug(candidate, 'candidate', 40)}.zip"


def _job_filename(row: sqlite3.Row, taken: set[str]) -> str:
    base = f"{_slug(row['company_name'] or row['board_token'], 'company', 40)}_{_slug(row['title'], 'role', 70)}"
    name = f"{base}.txt"
    n = 2
    while name.lower() in taken:      # two jobs can share a company and title
        name = f"{base}_{n}.txt"
        n += 1
    taken.add(name.lower())
    return name


def _locations(row: sqlite3.Row) -> str:
    try:
        return ", ".join(json.loads(row["locations"] or "[]"))
    except (ValueError, TypeError):
        return ""


def _job_document(row: sqlite3.Row) -> str:
    apply_url = row["apply_url"] or row["canonical_url"] or ""
    workplace = row["workplace_type"] or ("remote" if row["remote"] else "")
    head = [
        row["title"] or "Untitled role",
        row["company_name"] or row["board_token"],
        "",
        f"Apply:        {apply_url}",
        f"Posting:      {row['canonical_url'] or apply_url}",
        f"Location:     {_locations(row) or 'not stated'}",
    ]
    if workplace:
        head.append(f"Workplace:    {workplace}")
    if row["employment_type"]:
        head.append(f"Type:         {row['employment_type']}")
    if row["compensation"]:
        head.append(f"Compensation: {row['compensation']}")
    if row["team"] or row["department"]:
        head.append(f"Team:         {row['team'] or row['department']}")
    head += [
        f"Posted:       {(row['posted_at'] or '')[:10] or 'unknown'}",
        f"Source:       {row['source_ats']} ({row['board_token']})",
        f"Status:       {row['status']}",
        "",
        "=" * 72,
        "",
        (row["description_text"] or "(no description was published on the board)").strip(),
        "",
        "=" * 72,
        f"Apply: {apply_url}",
        "",
    ]
    return "\n".join(head)


EXPORT_COLUMNS = """
    id, source_ats, board_token, title, company_name, locations, remote,
    workplace_type, team, department, employment_type, compensation,
    apply_url, canonical_url, posted_at, status, description_text
"""


def fetch_for_export(conn: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    """Load the selected postings, preserving the caller's order."""
    ids = [int(i) for i in ids][:MAX_SELECTION]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = {
        r["id"]: r
        for r in conn.execute(f"SELECT {EXPORT_COLUMNS} FROM postings WHERE id IN ({marks})", ids)
    }
    return [rows[i] for i in ids if i in rows]


def build_zip(rows: list[sqlite3.Row], candidate: str) -> tuple[str, bytes]:
    """Return (filename, zip bytes)."""
    buf = io.BytesIO()
    taken: set[str] = set()
    index_lines = [
        f"{len(rows)} job description(s) for {candidate}",
        f"exported {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} by job-portal",
        "",
    ]
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(
        ["file", "company", "title", "location", "workplace", "posted", "source", "apply_url"]
    )

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in rows:
            name = _job_filename(row, taken)
            zf.writestr(name, _job_document(row))
            apply_url = row["apply_url"] or row["canonical_url"] or ""
            index_lines += [
                f"{row['company_name'] or row['board_token']} - {row['title'] or 'Untitled role'}",
                f"    file:  {name}",
                f"    apply: {apply_url}",
                "",
            ]
            writer.writerow([
                name,
                row["company_name"] or row["board_token"],
                row["title"] or "",
                _locations(row),
                row["workplace_type"] or "",
                (row["posted_at"] or "")[:10],
                row["source_ats"],
                apply_url,
            ])
        zf.writestr("APPLY_LINKS.txt", "\n".join(index_lines))
        zf.writestr("manifest.csv", csv_buf.getvalue())

    return bundle_name(len(rows), candidate), buf.getvalue()
