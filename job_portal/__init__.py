"""job-portal: discover ATS job boards broadly and sync their postings.

Standalone service. Knows nothing about any consumer - other apps read the
`postings` table (or, later, a read-only HTTP view of it). See docs/DEVELOPMENT.md.
"""

__version__ = "0.1.0"
