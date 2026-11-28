"""Human review of the fit evaluation labels.

The labels in eval_data/fit_v2/dataset.json were written by whoever built the
engine, which makes every gate number self graded: the engine is measured
against one person's opinion of the right answer, and that person wanted the
engine to pass. No amount of extra code fixes that. What this does is make the
review cheap enough to actually happen, and make the dataset say honestly how
much of it a person has checked.

    python -m job_portal.matching review-labels --reviewer "Soma"      # one at a time
    python -m job_portal.matching review-labels --list                 # what is left

Each reviewed pair gains a `review` block naming the reviewer, the date, and
whether they changed the label. `evaluate-v2` then reports its gates twice: over
every pair, and over the reviewed ones alone, which is the number worth quoting.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

DATA = Path(__file__).resolve().parent / "eval_data" / "fit_v2" / "dataset.json"
VERDICTS = ("good_fit", "needs_review", "stretch", "not_fit")


def load(path: Path = DATA) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save(data: dict, path: Path = DATA) -> None:
    path.write_text(json.dumps(data, indent=1, ensure_ascii=True) + "\n", encoding="utf-8")


def counts(data: dict) -> dict:
    pairs = data["pairs"]
    reviewed = [p for p in pairs if p.get("review")]
    return {"total": len(pairs), "reviewed": len(reviewed),
            "changed": sum(1 for p in reviewed if p["review"].get("changed")),
            "pending": len(pairs) - len(reviewed)}


def status_line(data: dict) -> str:
    c = counts(data)
    if c["reviewed"] == 0:
        return "no label has been reviewed by a person yet"
    who = sorted({p["review"].get("by", "") for p in data["pairs"] if p.get("review")} - {""})
    return (f"{c['reviewed']} of {c['total']} labels reviewed by {', '.join(who) or 'someone'}"
            f" ({c['changed']} changed)")


def record(pair: dict, reviewer: str, verdict: str, acceptable: list[str], note: str = "") -> dict:
    """Write a person's decision onto one pair. Returns the pair."""
    before = pair["expected"]["verdict"]
    pair["expected"]["verdict"] = verdict
    pair["expected"]["acceptable"] = sorted(set(acceptable or [verdict]))
    pair["review"] = {"by": reviewer, "at": date.today().isoformat(), "changed": verdict != before,
                      "was": before, **({"note": note} if note else {})}
    return pair


def refresh_status(data: dict) -> dict:
    """Keep the dataset's own label_status honest about how much was reviewed."""
    c = counts(data)
    if c["reviewed"] == 0:
        data["label_status"] = "authored_pending_human_review"
    elif c["pending"] == 0:
        data["label_status"] = "human_reviewed"
    else:
        data["label_status"] = f"partially_human_reviewed_{c['reviewed']}_of_{c['total']}"
    return data


# --- the interactive pass ---------------------------------------------------------

def _show(data: dict, pair: dict) -> None:
    profiles = {p["id"]: p for p in data["profiles"]}
    jobs = {j["id"]: j for j in data["jobs"]}
    from . import engine_v2, profile as profile_mod
    p, j, exp = profiles[pair["profile"]], jobs[pair["job"]], pair["expected"]
    text = profile_mod.profile_text(p["resume"])
    state = engine_v2.assess(text, j["text"], j["title"], preferences=p["preferences"])
    print("\n" + "=" * 78)
    print(f"CANDIDATE  {p['id']}: {p.get('note') or ''}")
    for line in text.splitlines()[:8]:
        print("   " + line[:96])
    print(f"\nJOB        {j['title']} ({j['group']})")
    for line in [x for x in j["text"].splitlines() if x.strip()][:14]:
        print("   " + line[:96])
    print(f"\nENGINE SAYS   {state['preliminary']['verdict']} (score {state['preliminary']['score']})")
    for c in state["conflicts"]:
        print(f"   possible conflict: {c['type']}: {c['text'][:80]}")
    print(f"CURRENT LABEL {exp['verdict']}   acceptable: {', '.join(exp['acceptable'])}")
    if pair.get("note"):
        print(f"   note: {pair['note']}")


def interactive(reviewer: str, only_pending: bool = True, path: Path = DATA) -> int:
    data = load(path)
    queue = [p for p in data["pairs"] if not (only_pending and p.get("review"))]
    if not queue:
        print("Nothing to review. " + status_line(data))
        return 0
    print(f"{len(queue)} label(s) to review. Enter accepts the current label; q saves and stops.")
    print("Verdicts: " + ", ".join(VERDICTS))
    done = 0
    for pair in queue:
        _show(data, pair)
        try:
            answer = input("\nYour verdict [Enter = keep, q = quit]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nstopped")
            break
        if answer in ("q", "quit"):
            break
        verdict = pair["expected"]["verdict"] if not answer else answer
        if verdict not in VERDICTS:
            print(f"   '{answer}' is not a verdict, skipping this one")
            continue
        extra = input("Also acceptable (comma separated, Enter for none): ").strip().lower()
        acceptable = [v.strip() for v in extra.split(",") if v.strip() in VERDICTS] + [verdict]
        note = input("Note (Enter to skip): ").strip()
        record(pair, reviewer, verdict, acceptable, note)
        done += 1
        save(refresh_status(data), path)
    save(refresh_status(data), path)
    print(f"\nSaved. {status_line(data)}")
    return done


def pending_list(path: Path = DATA) -> None:
    data = load(path)
    for pair in data["pairs"]:
        mark = "reviewed" if pair.get("review") else "PENDING "
        print(f"  {mark}  {pair['profile']:<14} {pair['job']:<20} labelled {pair['expected']['verdict']}")
    print("\n" + status_line(data))
