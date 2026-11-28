"""Release gates for fit engine v2, on the versioned labelled set
(eval_data/fit_v2/dataset.json).

    python -m job_portal.matching evaluate-v2 [--json]

The labels are marked authored_pending_human_review in the dataset itself: they
were written alongside the engine, so every number here is provisional until a
person reviews each label. The report says so at the top.

Verification is measured two ways. "preliminary" is the local rules alone.
"verified (oracle)" applies the corrections a correct verifier would make, derived
from the labels (confirm exactly the labelled conflicts, confirm the profession
match or mismatch, raise the labelled must_support requirements with the right
evidence id), through the real merge_verification. That isolates the engine's
verdict logic from the model; how often the real model makes those corrections is
measured separately with paid calls (see docs/fit-intelligence.md in Tailorbird).

Gates (targets from the release plan):
  good_fit precision >= 0.90 (verified)
  profession mismatch in a profile's top 5 < 5% (top k, k = min(5, compatible jobs a keyword search
  returns); defined this way after the first run, see the Tailorbird report)
  every labelled hard conflict, once verified, gives not_fit (experience and seniority
  shortfalls are soft: they cap at stretch)
  responsibilities never block
  common word traps (must_not_support) are never supported
  years parsing regression cases all pass
  verification changes verdicts (and in the labelled direction)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from . import classify, engine_v2, evidence, families, profile, rerank

DATA = Path(__file__).resolve().parent / "eval_data" / "fit_v2" / "dataset.json"
GATES = {"good_fit_precision": 0.90, "top5_mismatch_rate": 0.05}


def load() -> dict:
    return json.loads(DATA.read_text(encoding="utf-8"))


def _oracle(state: dict, exp: dict, profession_match: bool) -> dict:
    ids = state["index"]["items"]
    changes = []
    for req_sub, res_sub in exp["must_support"].items():
        row = next((r for r in state["rows"] if req_sub.lower() in r["text"].lower()), None)
        ev = next((it["id"] for it in ids if it["kind"] != "P" and res_sub.lower() in it["text"].lower()), None)
        if row and ev and row["status"] != "supported":
            changes.append({"id": row["id"], "status": "supported", "ev": [ev]})
    labelled = set(exp["conflicts"])
    conflicts = [{"type": c["type"], "id": c.get("requirement_id") or "", "confirmed": c["type"] in labelled}
                 for c in state["conflicts"] if not c["verified"]]
    return {"changes": changes, "conflicts": conflicts, "family_ok": profession_match,
            "seniority_ok": "seniority_far_above" not in labelled}


def _relevance(resume_text: str, job_text: str) -> float:
    a, b = evidence.distinctive(resume_text), evidence.distinctive(job_text)
    return len(a & b) / (len(b) ** 0.5 or 1)


def run() -> dict:
    data = load()
    profiles = {p["id"]: p for p in data["profiles"]}
    jobs = {j["id"]: j for j in data["jobs"]}
    texts = {pid: profile.profile_text(p["resume"]) for pid, p in profiles.items()}
    rows, failures = [], []
    t0 = time.time()
    for pair in data["pairs"]:
        p, j, exp = profiles[pair["profile"]], jobs[pair["job"]], pair["expected"]
        match = j["group"] in p["compatible_groups"]
        state = engine_v2.assess(texts[p["id"]], j["text"], j["title"], preferences=p["preferences"])
        final = engine_v2.merge_verification(state, _oracle(state, exp, match))
        pre_v, fin_v = state["preliminary"]["verdict"], final["final"]["verdict"]
        row = {"profile": p["id"], "job": j["id"], "expected": exp["verdict"], "acceptable": exp["acceptable"],
               "preliminary": pre_v, "verified": fin_v, "score_pre": state["preliminary"]["score"],
               "score_final": final["final"]["score"]}
        # responsibilities never block; traps never supported
        for r in final["rows"]:
            if r["category"] == "responsibility" and r["blocking"]:
                failures.append(f"{p['id']}/{j['id']}: responsibility blocks: {r['text']}")
        for trap in exp["must_not_support"]:
            for r in state["rows"]:
                if trap.lower() in r["text"].lower() and r["status"] == "supported":
                    failures.append(f"{p['id']}/{j['id']}: common word trap supported: {r['text']}")
        for req_sub in exp["must_support"]:
            r = next((r for r in final["rows"] if req_sub.lower() in r["text"].lower()), None)
            if r is None:
                failures.append(f"{p['id']}/{j['id']}: requirement not extracted: {req_sub}")
        if exp["conflicts"] and fin_v != "not_fit":
            row["conflict_gate"] = "fail"
        if fin_v == "not_fit" and not any(c["verified"] and not c.get("refuted") and c["type"] in engine_v2.HARD_CONFLICTS
                                          for c in final["conflicts"]):
            failures.append(f"{p['id']}/{j['id']}: not_fit without a verified conflict")
        rows.append(row)
    per_pair_ms = (time.time() - t0) * 1000 / max(len(data["pairs"]), 1)

    def precision(key):
        pred = [r for r in rows if r[key] == "good_fit"]
        return (sum(1 for r in pred if r["expected"] == "good_fit") / len(pred)) if pred else None, len(pred)

    def recall(key):
        gold = [r for r in rows if r["expected"] == "good_fit"]
        return sum(1 for r in gold if r[key] == "good_fit") / len(gold) if gold else None

    def acceptable(key):
        return sum(1 for r in rows if r[key] in r["acceptable"]) / len(rows)

    # top five per profile across every job, with and without the fit aware re-rank
    top5 = {"keyword": [], "reranked": []}
    for pid, p in profiles.items():
        items = [SimpleNamespace(row={"title": j["title"], "work_auth": 0, "workplace_type": None},
                                 similarity=_relevance(texts[pid], j["text"]), score=0, band="", jid=j["id"])
                 for j in jobs.values()]
        # only slots a compatible job could fill: a profile with three compatible
        # jobs in the set that a keyword search would return (any overlap at all)
        # is judged on its top three
        k = min(5, sum(1 for it in items if jobs[it.jid]["group"] in p["compatible_groups"] and it.similarity > 0))
        kw = sorted(items, key=lambda it: it.similarity, reverse=True)[:k]
        top5["keyword"] += [jobs[it.jid]["group"] not in p["compatible_groups"] for it in kw]
        rr = rerank.rerank([SimpleNamespace(**vars(it)) for it in items], texts[pid], p["preferences"])[:k]
        top5["reranked"] += [jobs[it.jid]["group"] not in p["compatible_groups"] for it in rr]

    years_fail = [c["text"] for c in data["years_cases"] if classify.years_required(c["text"]) != c["years"]]
    conflict_pairs = [r for r in rows if "conflict_gate" in r or any(
        p["expected"]["conflicts"] for p in data["pairs"] if p["profile"] == r["profile"] and p["job"] == r["job"])]
    conflict_fail = [f"{r['profile']}/{r['job']}" for r in rows if r.get("conflict_gate") == "fail"]
    changed = [r for r in rows if r["preliminary"] != r["verified"]]
    better = [r for r in changed if r["verified"] in r["acceptable"] and r["preliminary"] not in r["acceptable"]]
    worse = [r for r in changed if r["preliminary"] in r["acceptable"] and r["verified"] not in r["acceptable"]]
    prec_v, n_v = precision("verified")
    prec_p, n_p = precision("preliminary")
    mm = sum(top5["reranked"]) / len(top5["reranked"])
    gates = {
        "good_fit_precision_verified": {"value": prec_v, "n": n_v, "target": GATES["good_fit_precision"],
                                        "pass": prec_v is not None and prec_v >= GATES["good_fit_precision"]},
        "top5_profession_mismatch": {"value": round(mm, 3), "target": f"< {GATES['top5_mismatch_rate']}",
                                     "pass": mm < GATES["top5_mismatch_rate"]},
        "verified_conflicts_give_not_fit": {"failures": conflict_fail, "n": len(conflict_pairs), "pass": not conflict_fail},
        "responsibilities_never_block": {"pass": not any("responsibility blocks" in f for f in failures)},
        "common_words_not_evidence": {"pass": not any("trap supported" in f for f in failures)},
        "not_fit_only_with_verified_conflict": {"pass": not any("without a verified conflict" in f for f in failures)},
        "years_regressions": {"failures": years_fail, "n": len(data["years_cases"]), "pass": not years_fail},
        "verification_changes_verdicts": {"changed": len(changed), "better": len(better), "worse": len(worse),
                                          "pass": len(changed) > 0 and len(worse) == 0},
    }
    from . import review as label_review
    reviewed_keys = {(p["profile"], p["job"]) for p in data["pairs"] if p.get("review")}
    reviewed_rows = [r for r in rows if (r["profile"], r["job"]) in reviewed_keys]
    if reviewed_rows:
        pred = [r for r in reviewed_rows if r["verified"] == "good_fit"]
        reviewed_block = {
            "pairs": len(reviewed_rows),
            "good_fit_precision": (sum(1 for r in pred if r["expected"] == "good_fit") / len(pred)) if pred else None,
            "good_fit_predicted": len(pred),
            "acceptable_rate": round(sum(1 for r in reviewed_rows if r["verified"] in r["acceptable"]) / len(reviewed_rows), 3),
        }
    else:
        reviewed_block = {"pairs": 0, "note": "no label reviewed by a person yet, so every gate below is self graded"}
    return {
        "dataset_version": data["version"], "label_status": data["label_status"], "label_note": data["label_note"],
        "human_review": {"summary": label_review.status_line(data), **label_review.counts(data), "gates": reviewed_block},
        "engine": engine_v2.engine_version_string(), "pairs": len(rows), "profiles": len(profiles), "jobs": len(jobs),
        "families": len({families.family_of_title(j["title"]) for j in jobs.values()}),
        "gates": gates, "all_pass": all(g["pass"] for g in gates.values()),
        "metrics": {
            "good_fit_precision_preliminary": prec_p, "good_fit_predicted_preliminary": n_p,
            "good_fit_recall_preliminary": recall("preliminary"), "good_fit_recall_verified": recall("verified"),
            "acceptable_rate_preliminary": round(acceptable("preliminary"), 3),
            "acceptable_rate_verified": round(acceptable("verified"), 3),
            "exact_rate_verified": round(sum(1 for r in rows if r["verified"] == r["expected"]) / len(rows), 3),
            "top5_mismatch_keyword_only": round(sum(top5["keyword"]) / len(top5["keyword"]), 3),
            "top5_mismatch_reranked": round(mm, 3),
            "ms_per_pair": round(per_pair_ms, 1),
        },
        "other_failures": [f for f in failures if "trap" not in f and "responsibility" not in f and "without" not in f],
        "rows": rows,
    }


def format_report(r: dict) -> str:
    out = [f"Fit engine {r['engine']} on dataset {r['dataset_version']}: {r['pairs']} labelled pairs, "
           f"{r['profiles']} profiles, {r['jobs']} jobs, {r['families']} families",
           f"LABELS: {r['label_status']}. {r['label_note']}",
           f"HUMAN REVIEW: {r['human_review']['summary']}."
           + ("" if r["human_review"]["gates"]["pairs"] == 0 else
              f" On reviewed pairs alone: good_fit precision "
              f"{r['human_review']['gates']['good_fit_precision']}, "
              f"acceptable rate {r['human_review']['gates']['acceptable_rate']} "
              f"over {r['human_review']['gates']['pairs']} pairs."),
           "  Review them with: python -m job_portal.matching review-labels --reviewer YOURNAME", ""]
    for name, g in r["gates"].items():
        extra = {k: v for k, v in g.items() if k != "pass"}
        out.append(f"  [{'PASS' if g['pass'] else 'FAIL'}] {name}: {json.dumps(extra)}")
    out.append("")
    for k, v in r["metrics"].items():
        out.append(f"  {k}: {v}")
    if r["other_failures"]:
        out += ["", "Other problems:"] + [f"  {f}" for f in r["other_failures"]]
    miss = [x for x in r["rows"] if x["verified"] not in x["acceptable"]]
    if miss:
        out += ["", "Verified verdict outside the acceptable set:"]
        out += [f"  {x['profile']}/{x['job']}: expected {x['expected']} {x['acceptable']}, "
                f"preliminary {x['preliminary']} ({x['score_pre']}), verified {x['verified']} ({x['score_final']})" for x in miss]
    out.append("")
    out.append("ALL GATES PASS" if r["all_pass"] else "SOME GATES FAIL")
    return "\n".join(out)


def main(as_json: bool = False) -> int:
    r = run()
    print(json.dumps(r, indent=1) if as_json else format_report(r))
    return 0 if r["all_pass"] else 1

