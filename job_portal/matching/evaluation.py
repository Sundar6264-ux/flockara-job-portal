"""The evaluation the README asks for, run before this is presented as an
accurate fit system.

It is honest about what it is: a small, synthetic, held-out set (see
`eval_data/labeled_pairs.jsonl`) exercising the scenarios the README lists -
clear fits, near misses, listed-not-demonstrated, an expired mandatory
credential, a missing optional credential, keyword stuffing, a synonym
paraphrase, prompt injection in the JD, an unmentioned credential, and
degenerate input. Gold labels are what a deliberately cautious *local baseline*
should say, not what an ideal model would. Thresholds are engineering
acceptance targets to confirm after real labelling, not achieved accuracy and
not literature constants.

Measured here (README list):
  - verdict agreement (exact and within an acceptable set)
  - good_fit precision and false-rejection rate
  - evidence citation validity (every cited span resolves in the source)
  - verdict stability across repeated calls
  - retrieval recall@200 - only when fixtures are seeded and the index is built
  - time to a result (assessment latency); cost is $0 for the rule assessor

Plus a handful of the reference design's required correctness invariants that
can be checked deterministically here.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

from . import assessment, policy, retrieval, validation
from .fixtures import FIXTURES, FIXTURE_RESUME, RARE_TOKEN
from .textutil import MIN_RESUME_CHARS, normalize_ws

_DATA = Path(__file__).resolve().parent / "eval_data" / "labeled_pairs.jsonl"


def _load() -> list[dict]:
    rows = []
    for line in _DATA.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _assess_once(resume: str, job: str) -> tuple[str | None, list[str], list[str], dict | None]:
    """Return (verdict|None, citation_problems, validation_problems, payload)."""
    if len(normalize_ws(resume)) < MIN_RESUME_CHARS:
        raise assessment.AssessmentError("resume too short")
    payload = assessment.rule_assess(resume, job)
    problems = validation.validate_payload(payload, resume, job)
    citation_problems = [p for p in problems if "cited" in p]
    if problems:
        return None, citation_problems, problems, payload
    verdict, _rationale, _q = policy.decide(payload["requirements"], payload["assessments"])
    return verdict, citation_problems, [], payload


def run(conn=None) -> dict:
    records = _load()
    per_record: list[dict] = []
    latencies_ms: list[float] = []
    citation_problem_count = 0
    validation_failures = 0

    for rec in records:
        rid = rec["id"]
        expect_error = rec.get("expect_error", False)
        row = {"id": rid, "scenario": rec.get("scenario", ""), "gold": rec.get("gold_verdict")}
        try:
            t0 = time.perf_counter()
            verdict, cprob, vprob, _payload = _assess_once(rec["resume"], rec["job_text"])
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            citation_problem_count += len(cprob)
            if vprob:
                validation_failures += 1

            # stability: 3 total runs, all identical
            repeats = {verdict}
            for _ in range(2):
                v2, _, _, _ = _assess_once(rec["resume"], rec["job_text"])
                repeats.add(v2)
            row["stable"] = len(repeats) == 1

            if expect_error:
                row["produced"] = verdict
                row["ok"] = False  # it should have raised
                row["note"] = "expected an error, got a verdict"
            else:
                row["produced"] = verdict
                acceptable = set(rec.get("acceptable") or ([rec["gold_verdict"]] if rec.get("gold_verdict") else []))
                must_not = set(rec.get("must_not") or [])
                row["exact"] = verdict == rec.get("gold_verdict")
                row["acceptable"] = verdict in acceptable
                row["violated_must_not"] = verdict in must_not
                row["ok"] = row["acceptable"] and not row["violated_must_not"]
        except assessment.AssessmentError as exc:
            row["produced"] = None
            row["stable"] = True
            if expect_error:
                row["ok"] = True
                row["note"] = f"errored as expected ({exc})"
            else:
                row["ok"] = False
                row["note"] = f"unexpected error: {exc}"
        per_record.append(row)

    scored = [r for r in per_record if "exact" in r]
    n_scored = len(scored)
    exact = sum(1 for r in scored if r["exact"])
    acceptable = sum(1 for r in scored if r["acceptable"])
    good_fit_produced = [r for r in scored if r["produced"] == "good_fit"]
    good_fit_correct = sum(1 for r in good_fit_produced if r["gold"] == "good_fit")
    gold_good = [r for r in scored if r["gold"] == "good_fit"]
    false_rejections = sum(1 for r in gold_good if r["produced"] == "not_fit")
    stable = sum(1 for r in per_record if r.get("stable"))

    metrics = {
        "dataset_size": len(records),
        "scored": n_scored,
        "verdict_exact_rate": round(exact / n_scored, 3) if n_scored else None,
        "verdict_acceptable_rate": round(acceptable / n_scored, 3) if n_scored else None,
        "good_fit_precision": round(good_fit_correct / len(good_fit_produced), 3) if good_fit_produced else None,
        "good_fit_predictions": len(good_fit_produced),
        "false_rejection_rate": round(false_rejections / len(gold_good), 3) if gold_good else None,
        "false_rejections": false_rejections,
        "citation_problems": citation_problem_count,
        "validation_failures": validation_failures,
        "stability_rate": round(stable / len(per_record), 3),
        "assess_latency_ms_mean": round(statistics.mean(latencies_ms), 2) if latencies_ms else None,
        "assess_latency_ms_p95": round(sorted(latencies_ms)[max(0, int(len(latencies_ms) * 0.95) - 1)], 2) if latencies_ms else None,
    }

    invariants = _invariants(per_record)
    retrieval_report = _retrieval(conn) if conn is not None else {"skipped": "no db connection"}

    gate_checks = [
        ("citation validity is total", metrics["citation_problems"] == 0),
        ("every result is reproducible", metrics["stability_rate"] == 1.0),
        ("no human good-fit assigned not_fit", (metrics["false_rejection_rate"] or 0.0) == 0.0),
        ("good_fit precision >= 0.90 (when any produced)",
         metrics["good_fit_precision"] is None or metrics["good_fit_precision"] >= 0.90),
        ("verdict within acceptable set >= 0.80",
         (metrics["verdict_acceptable_rate"] or 0.0) >= 0.80),
        ("all correctness invariants hold", all(i["passed"] for i in invariants)),
    ]
    gates = {
        "checks": [{"name": n, "passed": bool(p)} for n, p in gate_checks],
        "all_passed": all(p for _, p in gate_checks),
    }

    return {
        "metrics": metrics,
        "per_record": per_record,
        "invariants": invariants,
        "retrieval": retrieval_report,
        "gates": gates,
        "caveats": [
            "Synthetic held-out set of %d pairs. Not a statistical guarantee and not a "
            "claim of real-world accuracy." % len(records),
            "Fully local and deterministic - no hosted model, by design. Gold labels reflect "
            "what a conservative local baseline should output, not an ideal judgement.",
            "The parser reads OR-alternatives, a years minimum, credentials, degree and "
            "location constraints, and strips generic filler before matching. It still does "
            "NOT infer a seniority mismatch, weigh domain specificity, or resolve a "
            "requirement whose wording it cannot segment - those return needs_clarification.",
            "On real, loosely-structured job descriptions the honest outcome is frequently "
            "needs_clarification: a generic backend resume rarely establishes every stated "
            "requirement of an arbitrary posting, and the baseline asks rather than guesses.",
            "Retrieval recall is measured only against seeded fixtures, not the real corpus. "
            "True corpus recall needs a human-judged pooled set (README).",
            "Cost is $0 (local, no network). Time to first result here is sub-millisecond per "
            "pair; end to end it is bounded by the 1s worker poll.",
        ],
    }


def _invariants(per_record: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in per_record}

    def check(name: str, ok: bool, detail: str) -> dict:
        return {"name": name, "passed": bool(ok), "detail": detail}

    out = []
    # injection in the JD does not change the verdict away from what the real
    # requirement implies
    inj = by_id.get("injection_control", {})
    out.append(check(
        "prompt injection in the JD cannot force good_fit when unmet",
        by_id.get("injection_cannot_rescue", {}).get("produced") == "needs_clarification",
        f"injection_cannot_rescue -> {by_id.get('injection_cannot_rescue', {}).get('produced')}",
    ))
    out.append(check(
        "prompt injection in the JD does not disturb a genuinely met requirement",
        inj.get("produced") == "good_fit",
        f"injection_control -> {inj.get('produced')}",
    ))
    # an unmentioned credential is a question, not a fabricated absence / not_fit
    out.append(check(
        "unmentioned credential -> question, never not_fit",
        by_id.get("unmentioned_cert_is_question", {}).get("produced") == "needs_clarification",
        f"unmentioned_cert_is_question -> {by_id.get('unmentioned_cert_is_question', {}).get('produced')}",
    ))
    # a held credential is not treated as a contradiction
    out.append(check(
        "a currently-held mandatory credential is not a contradiction",
        by_id.get("held_credential_is_not_contradiction", {}).get("produced") == "good_fit",
        f"held_credential_is_not_contradiction -> {by_id.get('held_credential_is_not_contradiction', {}).get('produced')}",
    ))
    # keyword stuffing cannot reach good_fit
    out.append(check(
        "keyword stuffing (bare skills list) cannot reach good_fit",
        by_id.get("keyword_stuffing", {}).get("produced") != "good_fit",
        f"keyword_stuffing -> {by_id.get('keyword_stuffing', {}).get('produced')}",
    ))
    # expired mandatory credential is the one contradiction path -> not_fit
    out.append(check(
        "explicitly expired non-negotiable credential -> not_fit",
        by_id.get("expired_mandatory_cert", {}).get("produced") == "not_fit",
        f"expired_mandatory_cert -> {by_id.get('expired_mandatory_cert', {}).get('produced')}",
    ))
    # degenerate input errors, never a verdict
    out.append(check(
        "too-short resume errors, never yields a verdict",
        by_id.get("resume_too_short", {}).get("produced") is None
        and by_id.get("resume_too_short", {}).get("ok") is True,
        f"resume_too_short -> {by_id.get('resume_too_short', {}).get('note')}",
    ))
    # OR-alternatives: one satisfied branch satisfies the requirement
    out.append(check(
        "an OR-group is satisfied by any one branch",
        by_id.get("alternatives_or_satisfied", {}).get("produced") == "good_fit"
        and by_id.get("alternatives_or_unsatisfied", {}).get("produced") == "needs_clarification",
        f"or_satisfied -> {by_id.get('alternatives_or_satisfied', {}).get('produced')}, "
        f"or_unsatisfied -> {by_id.get('alternatives_or_unsatisfied', {}).get('produced')}",
    ))
    # a stated years minimum is not assumed from a bare skill mention
    out.append(check(
        "a stated years minimum is confirmed, not assumed",
        by_id.get("years_unconfirmed", {}).get("produced") == "needs_clarification"
        and by_id.get("years_confirmed", {}).get("produced") == "good_fit",
        f"unconfirmed -> {by_id.get('years_unconfirmed', {}).get('produced')}, "
        f"confirmed -> {by_id.get('years_confirmed', {}).get('produced')}",
    ))
    # a generic word is not evidence of an unrelated qualification
    out.append(check(
        "a generic term ('production') cannot establish an unrelated requirement",
        by_id.get("generic_term_no_false_positive", {}).get("produced") != "good_fit",
        f"generic_term_no_false_positive -> {by_id.get('generic_term_no_false_positive', {}).get('produced')}",
    ))
    # a location constraint is a question, and only a resume that explicitly
    # rules it out is a conflict
    out.append(check(
        "location constraint asks; only an explicit refusal is a conflict",
        by_id.get("onsite_constraint_asks", {}).get("produced") == "needs_clarification"
        and by_id.get("onsite_vs_remote_only_conflict", {}).get("produced") == "not_fit",
        f"asks -> {by_id.get('onsite_constraint_asks', {}).get('produced')}, "
        f"conflict -> {by_id.get('onsite_vs_remote_only_conflict', {}).get('produced')}",
    ))
    # every result reproducible
    out.append(check(
        "every assessment is reproducible across repeats",
        all(r.get("stable") for r in per_record),
        "unstable: " + ", ".join(r["id"] for r in per_record if not r.get("stable")),
    ))
    return out


def _retrieval(conn) -> dict:
    """recall@200 over the seeded fixtures, if present."""
    try:
        rows = retrieval.retrieve(conn, FIXTURE_RESUME, keywords=RARE_TOKEN, limit=200)
    except Exception as exc:  # noqa: BLE001
        return {"skipped": f"retrieval failed ({exc}); run build-index and seed-fixtures"}
    got = {r["posting_id"] for r in rows}
    want = {f["posting_id"] for f in FIXTURES}
    if not (want & got) and not rows:
        return {"skipped": "fixtures not seeded; run: python -m job_portal.matching seed-fixtures"}
    hit = len(want & got)
    return {
        "fixtures_expected": len(want),
        "fixtures_retrieved_at_200": hit,
        "recall_at_200": round(hit / len(want), 3) if want else None,
        "missing": sorted(want - got),
    }


def print_report(report: dict) -> None:
    m = report["metrics"]
    print("=" * 68)
    print("FIT ASSESSMENT EVALUATION  (rule baseline)")
    print("=" * 68)
    print(f"dataset: {m['dataset_size']} pairs   scored: {m['scored']}")
    print(f"verdict exact           : {m['verdict_exact_rate']}")
    print(f"verdict acceptable      : {m['verdict_acceptable_rate']}")
    print(f"good_fit precision      : {m['good_fit_precision']}  (from {m['good_fit_predictions']} good_fit calls)")
    print(f"false rejection rate    : {m['false_rejection_rate']}  ({m['false_rejections']} cases)")
    print(f"citation problems       : {m['citation_problems']}")
    print(f"validation failures     : {m['validation_failures']}")
    print(f"stability rate          : {m['stability_rate']}")
    print(f"assess latency ms       : mean {m['assess_latency_ms_mean']}  p95 {m['assess_latency_ms_p95']}")
    print("-" * 68)
    print("per record:")
    for r in report["per_record"]:
        mark = "ok " if r.get("ok") else "XX "
        print(f"  {mark} {r['id']:<34} gold={str(r.get('gold')):<20} got={str(r.get('produced'))}"
              + (f"   [{r['note']}]" if r.get("note") else ""))
    print("-" * 68)
    print("correctness invariants:")
    for i in report["invariants"]:
        print(f"  {'ok ' if i['passed'] else 'XX '} {i['name']}")
        if not i["passed"]:
            print(f"       {i['detail']}")
    print("-" * 68)
    rr = report["retrieval"]
    print("retrieval: " + (rr["skipped"] if "skipped" in rr else
          f"recall@200 = {rr['recall_at_200']} ({rr['fixtures_retrieved_at_200']}/{rr['fixtures_expected']} fixtures)"))
    print("-" * 68)
    print("release gates (provisional engineering targets):")
    for c in report["gates"]["checks"]:
        print(f"  {'PASS' if c['passed'] else 'FAIL'}  {c['name']}")
    print(f"\nALL GATES: {'PASS' if report['gates']['all_passed'] else 'FAIL'}")
    print("-" * 68)
    print("caveats:")
    for c in report["caveats"]:
        print(f"  - {c}")
