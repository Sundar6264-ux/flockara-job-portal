"""CLI for the fit-check subsystem. Kept separate from `job_portal.cli` so no
existing file changes:

    python -m job_portal.matching build-index
    python -m job_portal.matching refresh-index
    python -m job_portal.matching search   --resume CV.txt [--keywords "..."] [--limit 20]
    python -m job_portal.matching assess   --resume CV.txt --posting-id 12345
    python -m job_portal.matching evaluate [--json]
    python -m job_portal.matching seed-fixtures
    python -m job_portal.matching unseed-fixtures [--owner qa-playwright]
    python -m job_portal.matching prune-cache [--days 30]

`build-index` / `refresh-index` only read `postings`; everything is written to
the additive `fit_*` tables.
"""

from __future__ import annotations

import argparse
import json
import sys

from .. import config, db
from . import assessment, evaluation, fixtures, index, persistence, policy, retrieval, validation


def _conn():
    cfg = config.load()
    conn = db.connect(cfg.db_path)
    persistence.init_schema(conn)
    return conn


def _read_resume(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read().strip()
    if len(text) < 40:
        raise SystemExit("resume text is too short")
    return text


def cmd_build_index(args) -> int:
    conn = _conn()
    try:
        print(json.dumps(index.refresh(conn, conn), indent=2))
    finally:
        conn.close()
    return 0


def cmd_search(args) -> int:
    conn = _conn()
    try:
        resume = _read_resume(args.resume)
        rows = retrieval.retrieve(conn, resume, keywords=args.keywords or "", limit=args.limit)
        for r in rows:
            print(f"{r['posting_id']:>10}  {r['lexical_rank']:8.3f}  {r['title'][:70]}  ({r['company_name'] or r['source_ats']})")
        print(f"\n{len(rows)} candidates")
    finally:
        conn.close()
    return 0


def cmd_assess(args) -> int:
    conn = _conn()
    try:
        resume = _read_resume(args.resume)
        snap = persistence.snapshot_get(conn, args.posting_id)
        job_text = persistence.description_for(conn, args.posting_id)
        if snap is None or job_text is None:
            raise SystemExit(f"posting {args.posting_id} is not in the fit index; run build-index first")
        payload = assessment.rule_assess(resume, job_text)
        problems = validation.validate_payload(payload, resume, job_text)
        if problems:
            print(json.dumps({"validation_failed": problems}, indent=2))
            return 2
        verdict, rationale, questions = policy.decide(payload["requirements"], payload["assessments"])
        print(json.dumps({
            "posting_id": args.posting_id,
            "title": snap["title"],
            "verdict": verdict,
            "rationale": rationale,
            "clarification_questions": questions,
            **payload,
        }, indent=2, ensure_ascii=False))
    finally:
        conn.close()
    return 0


def cmd_evaluate(args) -> int:
    conn = _conn()
    try:
        report = evaluation.run(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        evaluation.print_report(report)
    return 0 if report["gates"]["all_passed"] else 1


def cmd_review_labels(args) -> int:
    from . import review
    if args.list:
        review.pending_list()
        return 0
    if not args.reviewer:
        print("who is reviewing? pass --reviewer NAME")
        return 2
    review.interactive(args.reviewer, only_pending=not args.all)
    return 0


def cmd_build_token_df(args) -> int:
    from pathlib import Path
    from . import evidence
    conn = _conn()
    try:
        out = evidence.build_df(conn, Path(args.out) if args.out else evidence._DF_PATH)
    finally:
        conn.close()
    print(json.dumps(out))
    return 0


def cmd_evaluate_v2(args) -> int:
    from . import evaluation_v2
    return evaluation_v2.main(as_json=args.json)


def cmd_seed_fixtures(args) -> int:
    conn = _conn()
    try:
        n = fixtures.seed(conn)
        print(f"seeded {n} fixture postings (ids >= {fixtures.FIXTURE_ID_FLOOR})")
    finally:
        conn.close()
    return 0


def cmd_unseed_fixtures(args) -> int:
    conn = _conn()
    try:
        print(json.dumps(fixtures.unseed(conn, args.owner), indent=2))
    finally:
        conn.close()
    return 0


def cmd_prune_cache(args) -> int:
    conn = _conn()
    try:
        print(f"pruned {persistence.cache_prune(conn, args.days)} cache rows")
    finally:
        conn.close()
    return 0


def cmd_test(args) -> int:
    import unittest
    from pathlib import Path
    suite = unittest.defaultTestLoader.discover(
        str(Path(__file__).resolve().parent / "tests"), pattern="test_*.py"
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="job_portal.matching", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("build-index")
    sub.add_parser("refresh-index")

    s = sub.add_parser("search")
    s.add_argument("--resume", required=True)
    s.add_argument("--keywords", default="")
    s.add_argument("--limit", type=int, default=20)

    a = sub.add_parser("assess")
    a.add_argument("--resume", required=True)
    a.add_argument("--posting-id", type=int, required=True)

    e = sub.add_parser("evaluate")
    e.add_argument("--json", action="store_true")

    rl = sub.add_parser("review-labels")
    rl.add_argument("--reviewer", default="")
    rl.add_argument("--list", action="store_true")
    rl.add_argument("--all", action="store_true", help="revisit labels already reviewed")

    tdf = sub.add_parser("build-token-df")
    tdf.add_argument("--out", default="")

    e2 = sub.add_parser("evaluate-v2")
    e2.add_argument("--json", action="store_true")

    sub.add_parser("seed-fixtures")
    u = sub.add_parser("unseed-fixtures")
    u.add_argument("--owner", default=None)

    pc = sub.add_parser("prune-cache")
    pc.add_argument("--days", type=int, default=30)

    sub.add_parser("test")

    args = p.parse_args(argv)
    return {
        "build-index": cmd_build_index,
        "refresh-index": cmd_build_index,
        "search": cmd_search,
        "assess": cmd_assess,
        "evaluate": cmd_evaluate,
        "evaluate-v2": cmd_evaluate_v2,
        "build-token-df": cmd_build_token_df,
        "review-labels": cmd_review_labels,
        "seed-fixtures": cmd_seed_fixtures,
        "unseed-fixtures": cmd_unseed_fixtures,
        "prune-cache": cmd_prune_cache,
        "test": cmd_test,
    }[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
