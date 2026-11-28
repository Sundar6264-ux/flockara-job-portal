"""Fit engine v2: a deterministic PRELIMINARY fit, optional VERIFICATION, and a
FINAL fit recomputed from the verified evidence.

Stage 1 (here, free, local): classify every job line (classify.py), match each
requirement against the candidate evidence index with distinctive evidence only
(evidence.py), read experience minimums in context, job family and seniority
alignment (families.py), and possible hard conflicts. From those, a scored
preliminary verdict. It ranks and guides; it is never the authority on its own.

Stage 2 (verifier, elsewhere): structured corrections keyed by requirement id
and evidence id. merge_verification() validates each one here and re-runs the
SAME verdict function, so verification can upgrade, downgrade or confirm, can
remove unsupported evidence, add verified evidence and confirm or refute
conflicts. The first verdict never survives just because it came first.

Verdicts: good_fit, needs_review, stretch, not_fit. A final not_fit requires at
least one VERIFIED hard conflict; a missing responsibility, preferred skill or
ambiguous years requirement can never produce it.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import classify, degrees, evidence, families
from .textutil import normalize_ws, sentences, sha256_text, token_set

ENGINE_VERSION = "2.3"
CANONICAL_SCHEMA_VERSION = "2"
VERDICTS = ("good_fit", "needs_review", "stretch", "not_fit")

# status value toward coverage
_VALUE = {"supported": 1.0, "listed": 0.6, "partial": 0.5, "weak": 0.15, "not_shown": 0.0, "uncertain": 0.5,
          "conflict": 0.0}
# verdict thresholds (versioned with ENGINE_VERSION)
GOOD_SCORE, GOOD_COVERAGE, GOOD_FAMILY, GOOD_SENIORITY = 70, 0.6, 0.8, 0.75
STRETCH_SCORE, STRETCH_FAMILY = 45, 0.4

CONFLICT_TYPES = ("profession_mismatch", "seniority_far_above", "experience_far_below", "missing_required_credential",
                  "expired_credential", "work_authorization", "location", "missing_required_degree", "language",
                  "student_only_role", "eligibility")
# Hard conflicts make a job not_fit once verified. Soft ones (an experience or
# seniority shortfall: employers bend these) cap the verdict at stretch and never
# make it not_fit.
HARD_CONFLICTS = frozenset({"profession_mismatch", "missing_required_credential", "expired_credential",
                            "work_authorization", "location", "missing_required_degree", "student_only_role", "language",
                            "eligibility"})
SOFT_CONFLICTS = frozenset({"experience_far_below", "seniority_far_above"})
_STUDENT_ROLE = re.compile(r"\b(intern|internship|co-?op|new grad\w*|university grad\w*|graduate program|campus hire|"
                           r"apprentice(?:ship)?)\b", re.I)


def _years_eval(req: dict, index: dict) -> dict:
    """explicitly_met | inferred_met | uncertain | not_met | not_applicable, with evidence ids.
    Explicit: a resume line states N years alongside the skill. Inferred: dated roles
    whose own lines show the skill (or all dated roles, for a general ask). not_met
    only with complete dates and well short of the ask; that alone is never a
    conflict unless far short (see _possible_conflicts)."""
    need = req.get("years")
    if not need:
        return {"state": "not_applicable", "evidence": [], "years": None}
    skills = evidence.skills_in(req["text"])
    words = evidence.distinctive(req["text"]) - {"years", "year"}
    for it in index["items"]:
        if it["kind"] in ("W", "U", "S"):
            m = re.search(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)", it["text"], re.I)
            if m and (skills & evidence.skills_in(it["text"]) or len(words & evidence.distinctive(it["text"])) >= 1):
                if int(m.group(1)) >= need:
                    return {"state": "explicitly_met", "evidence": [it["id"]], "years": int(m.group(1))}
    roles = index.get("roles") or []
    if not roles or any(r.get("months") is None for r in roles):
        return {"state": "uncertain", "evidence": [], "years": index.get("total_years")}
    specific = bool(skills or words)
    # a role whose title is in the ask's own family group counts too
    # ("5+ years of B2B marketing experience" and a Marketing Manager role)
    ask_family = families.family_of_title(req["text"])
    months, cited = 0, []
    for r in roles:
        own = [it for it in index["items"] if it.get("role") == r["id"] or it["id"] == r["id"]]
        text = " ".join(it["text"] for it in own)
        role_family = families.family_of_title(r["title"])
        same_family = ask_family != "other" and (role_family == ask_family or (
            families.group(ask_family) == families.group(role_family) == "software"))
        if not specific or same_family or skills & evidence.skills_in(text) \
                or len(words & evidence.distinctive(text)) >= min(2, len(words)):
            months += r["months"] or 0
            cited.append(r["id"])
    total = index.get("total_years") or 0
    got = round(months / 12, 1)
    if got >= need:
        return {"state": "inferred_met", "evidence": cited[:3], "years": got}
    if total and total < need * 0.75:
        # every role is dated and even all of them together fall well short
        return {"state": "not_met", "evidence": [], "years": got}
    return {"state": "uncertain", "evidence": cited[:3], "years": got}


def _pref(index: dict, *names) -> str:
    prefs = {k.lower(): str(v).lower() for k, v in (index.get("preferences") or {}).items()}
    for n in names:
        if prefs.get(n):
            return prefs[n]
    return ""


def _pref_id(index: dict, name: str) -> list[str]:
    return [it["id"] for it in index["items"] if it["kind"] == "P" and it["text"].lower().startswith(name.replace("_", " "))]


def _evaluate(req: dict, index: dict, resume_text: str) -> dict:
    cat = req["category"]
    row = {**req, "blocking": cat in classify.CORE and req.get("importance") != "preferred", "status": "not_shown", "evidence": [], "basis": "",
           "years_state": None, "source": "rules"}
    if cat in classify.EXCLUDED:
        row.update(status="excluded")
        return row
    if cat == "experience":
        ye = _years_eval(req, index)
        row["years_state"] = ye["state"]
        row["status"] = {"explicitly_met": "supported", "inferred_met": "supported", "uncertain": "uncertain",
                         "not_met": "not_shown"}.get(ye["state"], "uncertain")
        row["evidence"] = ye["evidence"]
        row["basis"] = f"{ye['state'].replace('_', ' ')} ({ye['years']} years shown)" if ye["years"] is not None else ye["state"]
        # the skill part of an experience line still needs its own evidence
        m = evidence.match(index, req["text"], req.get("alternatives"))
        if m["status"] in ("not_shown", "weak") and row["status"] == "supported" and (evidence.skills_in(req["text"])):
            row["status"], row["basis"] = "partial", "years shown, the named skill is not"
        return row
    if cat == "education":
        from .assessment import _assess_degree
        from .requirements import Requirement
        a = _assess_degree(resume_text, Requirement(id=req["id"], text=req["text"], importance=req["importance"],
                                                     constraints=req["constraints"]), req["constraints"])
        row["status"] = {"supported": "supported", "transferable": "partial"}.get(a.status, "not_shown")
        row["evidence"] = [it["id"] for it in index["items"] if it["kind"] == "D"
                           and any(normalize_ws(e) in normalize_ws(it["text"]) or normalize_ws(it["text"]) in normalize_ws(e)
                                   for e in a.resume_evidence)][:1]
        row["basis"] = a.relation or a.explanation[:120]
        return row
    if cat == "legal_work_auth":
        needs = _pref(index, "sponsorship_required")
        text = req["text"].lower()
        no_sponsor = bool(re.search(r"(no|not|unable to|cannot|without)\b.{0,30}sponsor|citizen|green card|u\.?s\.? person|itar|clearance", text))
        if needs in ("true", "yes", "1") and no_sponsor:
            row.update(status="conflict", evidence=_pref_id(index, "sponsorship_required"),
                       basis="the posting cannot sponsor; your profile says you need sponsorship")
        elif needs in ("false", "no", "0") or _pref(index, "work_authorization"):
            row.update(status="supported", evidence=_pref_id(index, "work_authorization") or _pref_id(index, "sponsorship_required"),
                       basis="your work authorization answer")
        else:
            row.update(status="uncertain", basis="work authorization is not in your profile")
        return row
    if cat == "location":
        remote_only = "remote" in _pref(index, "remote_preference") and "only" in _pref(index, "remote_preference")
        onsite = bool(re.search(r"on-?site|in[- ]office|days? (?:a|per) week in|hybrid", req["text"], re.I))
        if remote_only and onsite and _pref(index, "relocation") in ("no", "false", "0"):
            row.update(status="conflict", evidence=_pref_id(index, "remote_preference"),
                       basis="the posting needs office time; your profile says remote only")
        else:
            row.update(status="uncertain", basis="location fit is yours to judge")
        return row
    if cat == "hard_eligibility":
        row.update(status="uncertain", basis="an eligibility condition a resume cannot show")
        return row
    if cat == "certification_clearance":
        # A credential is held or not: an RN licence is not a Nurse Practitioner
        # licence. Every naming term (acronyms included) must appear in one
        # resume line (two thirds of them when the name is long).
        terms = _cred_terms(req["constraints"].get("credential") or req["text"])
        if not terms:
            row.update(status="uncertain", basis="the credential is not named")
            return row
        need = len(terms) if len(terms) <= 2 else -(-2 * len(terms) // 3)
        hits = [it for it in index["items"] if it["kind"] != "P" and len(terms & _cred_terms(it["text"])) >= need]
        held = [it for it in hits if it["kind"] == "C"]
        if held:
            row.update(status="supported", evidence=[held[0]["id"]], basis="certification listed")
        elif hits:
            row.update(status="partial", evidence=[hits[0]["id"]], basis="named in your resume, not listed as held")
        return row
    m = evidence.match(index, req["text"], req.get("alternatives"))
    row.update(status=m["status"], evidence=m["evidence"], basis=m["basis"])
    return row


_CRED_GENERIC = frozenset("""license licence licensed licenses certification certifications certified certificate
registration registered credential credentials active valid current unrestricted state required preferred must hold
have possess class good standing eligible eligibility obtain ability""".split())


def _cred_terms(text: str) -> frozenset[str]:
    """The words that name a credential: distinctive words plus acronyms (RN, CDL, BLS)."""
    acr = {a.lower() for a in re.findall(r"\b[A-Z]{2,6}\b", text or "")}
    return frozenset((set(evidence.distinctive(text)) | acr) - _CRED_GENERIC)


_MANDATORY = re.compile(r"\b(must|required|requires|mandatory|non-negotiable|need to have|minimum)\b", re.I)


def _possible_conflicts(rows: list[dict], job: dict, index: dict, resume_text: str) -> list[dict]:
    out = []
    if families.clear_profession_mismatch(job["family"], set(index.get("families") or [])):
        out.append({"type": "profession_mismatch", "requirement_id": None, "verified": False, "evidence": [],
                    "text": f"The role is {job['family'].replace('_', ' ')}; your roles are "
                            f"{', '.join(f.replace('_', ' ') for f in index['families'])}."})
    if _STUDENT_ROLE.search(job["title"] or "") and (index.get("professional_years") or 0) >= 2:
        out.append({"type": "student_only_role", "requirement_id": None, "verified": False, "evidence": [],
                    "text": "The role is for students or new graduates; your resume shows "
                            f"{index.get('professional_years')} years of professional experience."})
    gap = families.seniority_gap(job["title"], index.get("professional_years"), index.get("titles") or [])
    if gap >= 3:
        out.append({"type": "seniority_far_above", "requirement_id": None, "verified": False, "evidence": [],
                    "text": f"The role is {families.job_level(job['title'])} level; your experience reads {index['level']}."})
    for r in rows:
        if r["category"] == "experience" and r.get("years_state") == "not_met" and (r.get("years") or 0) >= 5:
            out.append({"type": "experience_far_below", "requirement_id": r["id"], "verified": False, "evidence": [],
                        "text": r["text"]})
        if r["category"] == "certification_clearance" and r["status"] == "not_shown" and _MANDATORY.search(r["text"]) \
                and r["importance"] != "preferred":
            out.append({"type": "missing_required_credential", "requirement_id": r["id"], "verified": False,
                        "evidence": [], "text": r["text"]})
        if r["category"] == "education" and r["status"] == "not_shown" and _MANDATORY.search(r["text"]) \
                and not (r["constraints"] or {}).get("degree_or_equivalent"):
            out.append({"type": "missing_required_degree", "requirement_id": r["id"], "verified": False,
                        "evidence": [], "text": r["text"]})
        if r["status"] == "conflict":
            out.append({"type": "work_authorization" if r["category"] == "legal_work_auth" else "location",
                        "requirement_id": r["id"], "verified": True, "evidence": r["evidence"], "text": r["text"],
                        "verified_by": "your profile"})
    from .assessment import _contradiction
    for r in rows:
        if r["category"] == "certification_clearance":
            hit = _contradiction(resume_text, r["text"])
            if hit:
                out.append({"type": "expired_credential", "requirement_id": r["id"], "verified": True, "evidence": [],
                            "text": r["text"], "verified_by": "your resume"})
    return out


def _mean(vals):
    return sum(vals) / len(vals) if vals else None


def decide(rows: list[dict], job: dict, index: dict, conflicts: list[dict], *, verified: bool) -> dict:
    """The one verdict function, for the preliminary and the final fit alike."""
    by_cat = lambda *cats: [r for r in rows if r["category"] in cats]
    core_scored = by_cat("required_skill", "experience", "education", "certification_clearance")
    req_cov = _mean([_VALUE.get(r["status"], 0) for r in core_scored])
    pref_cov = _mean([_VALUE.get(r["status"], 0) for r in by_cat("preferred_skill")])
    resp_cov = _mean([_VALUE.get(r["status"], 0) for r in by_cat("responsibility")])
    fam = families.compatibility(job["family"], set(index.get("families") or []))
    sen = families.seniority_score(families.seniority_gap(job["title"], index.get("professional_years"), index.get("titles") or []))
    parts = [(req_cov, 0.50), (fam, 0.25), (sen, 0.10), (pref_cov, 0.10), (resp_cov, 0.05)]
    have = [(v, w) for v, w in parts if v is not None]
    score = round(100 * sum(v * w for v, w in have) / sum(w for _, w in have)) if have else 0
    live = [c for c in conflicts if not c.get("refuted")]
    hard = [c for c in live if c["verified"] and c["type"] in HARD_CONFLICTS]
    soft = [c for c in live if c["verified"] and c["type"] in SOFT_CONFLICTS]
    possible = [c for c in live if not c["verified"]]
    confidence = "high" if len(core_scored) >= 3 and job["family"] != "other" else "medium" if core_scored else "low"
    uncertain_elig = [r for r in rows if r["category"] in ("education", "certification_clearance") and r["status"] == "not_shown"
                      and r["importance"] != "preferred"]
    if hard:
        verdict = "not_fit"
    elif possible and any(c["type"] == "profession_mismatch" for c in possible):
        verdict = "not_fit" if not verified else "needs_review"   # unverified: preliminary only; verified refutation removes it
    elif confidence == "low":
        verdict = "needs_review"
    elif (score >= GOOD_SCORE and fam >= GOOD_FAMILY and (req_cov or 0) >= GOOD_COVERAGE and sen >= GOOD_SENIORITY
          and not possible and not uncertain_elig and not soft):
        verdict = "good_fit"
    elif soft and score >= STRETCH_SCORE:
        verdict = "stretch"          # a verified shortfall: worth trying, not a good fit
    elif score >= STRETCH_SCORE and fam >= STRETCH_FAMILY:
        verdict = "stretch" if not (possible or uncertain_elig) or score < GOOD_SCORE else "needs_review"
    else:
        # Little in common and nothing proven either way: not a stretch, and not a
        # not_fit either (that needs a verified conflict). Worth a human look at most.
        verdict = "needs_review"
    return _explain(verdict, score, confidence, rows, index, hard, possible, fam, req_cov, soft)


def _explain(verdict, score, confidence, rows, index, hard, possible, fam, req_cov, soft=()) -> dict:
    text_of = {it["id"]: it["text"] for it in index["items"]}
    strengths = [{"requirement_id": r["id"], "text": r["text"], "evidence": [text_of.get(e, "")[:200] for e in r["evidence"][:2]]}
                 for r in rows if r["status"] == "supported" and r["category"] in ("required_skill", "experience",
                                                                                    "education", "certification_clearance")][:5]
    gaps = [{"requirement_id": r["id"], "text": r["text"], "category": r["category"]}
            for r in rows if r["category"] in ("required_skill", "experience", "education", "certification_clearance")
            and r["status"] in ("not_shown", "weak")][:6]
    cov = f"{round(100 * (req_cov or 0))}% of the stated requirements are shown in your resume"
    reason = {
        "not_fit": "A hard conflict: " + (hard[0]["text"] if hard else (possible[0]["text"] if possible else "")),
        "good_fit": f"Strong match: {cov}, in the same line of work.",
        "stretch": f"Possible, with gaps: {cov}" + (". The role is adjacent to your experience." if fam < 0.8 else ".")
                   + (f" Verified shortfall: {soft[0]['text']}" if soft else ""),
        "needs_review": ("Not enough clear requirements to judge; read the posting." if confidence == "low"
                         else f"Little in common: {cov}." if score < STRETCH_SCORE and not possible
                         else f"{cov}, but something important is unconfirmed (" +
                         (possible[0]["type"].replace('_', ' ') if possible else "a required degree or credential") + ")."),
    }[verdict]
    return {"verdict": verdict, "score": score, "confidence": confidence, "reason": reason, "strengths": strengths,
            "gaps": gaps, "conflicts": hard + [{**c, "soft": True} for c in soft] + possible}


def job_hash_for(title: str, job_text: str) -> str:
    return sha256_text(normalize_ws(title) + "\n" + normalize_ws(job_text))


def assess(resume_text: str, job_text: str, title: str, *, preferences: dict | None = None) -> dict:
    """The preliminary fit, uncached. Pure: same inputs, same output."""
    index = evidence.build_index(resume_text=resume_text, preferences=preferences)
    job = {"title": normalize_ws(title), "family": families.family_of_title(title),
           "level": families.job_level(title)}
    rows = [_evaluate(r, index, resume_text) for r in classify.extract(job_text)]
    conflicts = _possible_conflicts(rows, job, index, resume_text)
    pre = decide(rows, job, index, conflicts, verified=False)
    return {"index": index, "job": job, "rows": rows, "conflicts": conflicts, "preliminary": pre}


def engine_versions() -> dict:
    return {"engine": ENGINE_VERSION, "canonical": CANONICAL_SCHEMA_VERSION,
            "evidence_index": evidence.EVIDENCE_INDEX_VERSION}


def engine_version_string() -> str:
    return f"v{ENGINE_VERSION}.canon{CANONICAL_SCHEMA_VERSION}.idx{evidence.EVIDENCE_INDEX_VERSION}"


# --- verification ------------------------------------------------------------

# What an explicit contradiction on a requirement line means (merge_verification).
# A "conflict" on an ordinary skill line is not meaningful and is rejected.
_CONFLICT_OF_CATEGORY = {"legal_work_auth": "work_authorization", "certification_clearance": "missing_required_credential",
                         "location": "location", "education": "missing_required_degree",
                         "experience": "experience_far_below", "hard_eligibility": "eligibility"}


def merge_verification(state: dict, corrections: dict, *, model: str = "", prompt_version: str = "") -> dict:
    """Apply a verifier's structured corrections, each validated, then recompute.
    corrections: {"changes": [{"id", "status", "ev": [...]}],
                  "conflicts": [{"type", "id", "confirmed", "ev": [...]}],
                  "family_ok": bool|None, "seniority_ok": bool|None}"""
    index = state["index"]
    ids = {it["id"]: it for it in index["items"]}
    rows = [dict(r) for r in state["rows"]]
    by_id = {r["id"]: r for r in rows}
    conflicts = [dict(c) for c in state["conflicts"]]
    applied, rejected = [], []
    for ch in (corrections or {}).get("changes") or []:
        rid, status = str(ch.get("id", "")), ch.get("status")
        ev = [e for e in (ch.get("ev") or []) if isinstance(e, str)]
        r = by_id.get(rid)
        if r is None or r["status"] == "excluded":
            rejected.append({"id": rid, "why": "unknown or excluded requirement"}); continue
        if status not in ("supported", "partial", "not_shown", "conflict"):
            rejected.append({"id": rid, "why": f"status {status!r} not allowed"}); continue
        bad = [e for e in ev if e not in ids]
        if bad:
            rejected.append({"id": rid, "why": f"evidence id not in the index: {bad[0]}"}); continue
        if status in ("supported", "partial") and not ev:
            rejected.append({"id": rid, "why": "a raise needs evidence ids"}); continue
        if status in ("supported", "partial") and all(ids[e]["kind"] == "P" for e in ev) and r["category"] not in (
                "legal_work_auth", "location"):
            rejected.append({"id": rid, "why": "a preference is not evidence of a skill"}); continue
        if status == "supported" and r["category"] == "experience" and r.get("years"):
            shown = [int(m.group(1)) for e in ev for m in re.finditer(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)", ids[e]["text"], re.I)]
            roles = [e for e in ev if ids[e]["kind"] == "R"]
            months = sum((next((x["months"] for x in index["roles"] if x["id"] == e), 0) or 0) for e in roles)
            if (not shown or max(shown) < r["years"]) and months / 12 < r["years"]:
                status = "partial"      # years not shown by the cited evidence: related at most
        if status == "conflict":
            ctype = _CONFLICT_OF_CATEGORY.get(r["category"])
            if ctype is None:
                rejected.append({"id": rid, "why": f"a {r['category']} line cannot be a conflict"}); continue
            if not ev:
                rejected.append({"id": rid, "why": "a conflict needs evidence ids"}); continue
            if not any(c["type"] == ctype and c.get("requirement_id") == rid for c in conflicts):
                conflicts.append({"type": ctype, "requirement_id": rid, "verified": True, "evidence": ev, "text": r["text"],
                                  "verified_by": "verification"})
        if status != r["status"]:
            applied.append({"id": rid, "from": r["status"], "to": status})
        r.update(status=status, evidence=ev[:3] if status != "not_shown" else [], source="verification",
                 rule_status=r.get("rule_status", r["status"]))
    for cf in (corrections or {}).get("conflicts") or []:
        ctype, confirmed = cf.get("type"), cf.get("confirmed")
        cid = str(cf.get("id") or "").strip()
        cid = "" if cid in ("-", "none", "null") else cid
        match = [c for c in conflicts if c["type"] == ctype and (not cid or c.get("requirement_id") == cid)]
        if not match:
            rejected.append({"id": str(cf.get("id") or ctype), "why": "no such possible conflict"}); continue
        for c in match:
            if c["verified"] and c.get("verified_by") != "verification" and not confirmed:
                continue                   # conflicts proven by the resume or profile are not overruled
            if confirmed:
                c.update(verified=True, verified_by="verification")
            else:
                c["refuted"] = True
            applied.append({"id": c.get("requirement_id") or ctype, "conflict": ctype, "confirmed": bool(confirmed)})
    for key, ctype in (("family_ok", "profession_mismatch"), ("seniority_ok", "seniority_far_above")):
        val = (corrections or {}).get(key)
        if val is None:
            continue
        for c in conflicts:
            if c["type"] == ctype:
                if val is False:
                    c.update(verified=True, verified_by="verification")
                else:
                    c["refuted"] = True
    final = decide(rows, state["job"], index, conflicts, verified=True)
    return {**state, "rows": rows, "conflicts": conflicts, "final": final,
            "verification": {"status": "verified", "source": "verification", "model": model,
                             "prompt_version": prompt_version,
                             "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "changes": applied, "rejected": rejected}}


# --- the canonical v2 shape ---------------------------------------------------------

def to_canonical(state: dict, *, resume_version: str, job_hash: str, posting_id: int | None = None) -> dict:
    index = state["index"]
    text_of = {it["id"]: it["text"] for it in index["items"]}
    pre = state["preliminary"]
    fin = state.get("final") or pre
    ver = state.get("verification") or {"status": "none", "source": "rules"}
    rows = [{"id": r["id"], "text": r["text"], "category": r["category"], "importance": r["importance"],
             "blocking": r["blocking"], "status": r["status"], "evidence": [text_of.get(e, "") for e in r["evidence"]],
             "evidence_ids": r["evidence"], "basis": r["basis"], "years": r.get("years"),
             "years_state": r.get("years_state"), "constraints": r.get("constraints") or {},
             "alternatives": r.get("alternatives") or [], "source": r.get("source", "rules"),
             "rule_status": r.get("rule_status", r["status"]), "clarification_question": None}
            for r in state["rows"] if r["status"] != "excluded"]

    def pick(pred):
        return [{"id": r["id"], "text": r["text"], "importance": r["importance"], "category": r["category"],
                 "evidence": r["evidence"], "source": r["source"]} for r in rows if pred(r)]

    core = ("required_skill", "experience", "education", "certification_clearance")
    out = {
        "schema": "flockara.canonical_fit",
        "schema_version": CANONICAL_SCHEMA_VERSION,
        "engine": engine_versions(),
        "resume_version": resume_version,
        "evidence_index_version": index["index_version"],
        "job": {"content_hash": job_hash, "posting_id": posting_id, **state["job"]},
        "candidate": {"families": index["families"], "level": index["level"], "total_years": index["total_years"]},
        "preliminary": {k: pre[k] for k in ("verdict", "score", "confidence", "reason", "strengths", "gaps", "conflicts")},
        "verification": ver,
        "final": {**{k: fin[k] for k in ("verdict", "score", "confidence", "reason", "strengths", "gaps", "conflicts")},
                  "source": "verified" if ver["status"] == "verified" else "preliminary"},
        # compatibility with every existing consumer (chips, guidance, templates)
        "verdict": fin["verdict"],
        "rationale": fin["reason"],
        "supported": pick(lambda r: r["status"] == "supported" and r["category"] in core),
        "transferable": pick(lambda r: r["status"] in ("partial", "listed") and r["category"] in core),
        "missing": pick(lambda r: r["status"] in ("not_shown", "weak") and r["category"] in core),
        "preferred_gaps": pick(lambda r: r["status"] in ("not_shown", "weak") and r["category"] == "preferred_skill"),
        "hard_blockers": [{"id": c.get("requirement_id") or c["type"], "text": c["text"], "type": c["type"],
                           "evidence": [text_of.get(e, "") for e in c.get("evidence") or []]}
                          for c in fin["conflicts"] if c["verified"]],
        "possible_conflicts": [{"type": c["type"], "text": c["text"]} for c in fin["conflicts"] if not c["verified"]],
        "clarifications": [{"requirement_id": g["requirement_id"], "question": f"Does your experience cover: {g['text'][:160]}?"}
                           for g in fin["gaps"][:3]],
        "counts": {"requirements": len(rows), "core": sum(1 for r in rows if r["category"] in core),
                   "supported": sum(1 for r in rows if r["status"] == "supported"),
                   "responsibilities": sum(1 for r in rows if r["category"] == "responsibility"),
                   "unresolved_blocking": sum(1 for r in rows if r["category"] in core and r["status"] in ("not_shown", "weak"))},
        "requirements": rows,
        "ai": None,
    }
    if ver["status"] == "verified":
        out["ai"] = {"reviewed": True, "rule_verdict": pre["verdict"], "refined_verdict": fin["verdict"],
                     "summary": fin["reason"], "applied": ver["changes"], "rejected": ver["rejected"],
                     "strengths": [s["text"][:160] for s in fin["strengths"]],
                     "gaps": [g["text"][:160] + " (not shown in the resume)" for g in fin["gaps"][:5]],
                     "clarifications": [c["question"] for c in out["clarifications"]]}
    return out


def state_from_canonical(fit: dict) -> dict | None:
    """Canonical fits are self contained only for display; merging needs the
    engine state, which bridge.py recomputes (cached) from the same inputs."""
    return None


# --- cached entry point --------------------------------------------------------

from functools import lru_cache as _lru_cache


@_lru_cache(maxsize=32)
def _index_cached(resume_text: str, prefs_json: str) -> dict:
    return evidence.build_index(resume_text=resume_text, preferences=json.loads(prefs_json) or None)


def index_for(resume_text: str, preferences: dict | None) -> dict:
    return _index_cached(resume_text, json.dumps(preferences or {}, sort_keys=True))


def assess_cached(conn, resume_text: str, job_text: str, title: str, *, preferences: dict | None = None,
                  job_hash: str | None = None, cached_only: bool = False):
    """(state, resume_version, job_hash) or None when cached_only and not cached.
    resume_version is the evidence index version (resume text plus preferences),
    so a changed resume OR changed preferences is a new identity. The cache holds
    the state without the index (rebuilt, memoized, from the same text)."""
    from . import persistence
    index = index_for(resume_text, preferences)
    rv = index["index_version"]
    jh = job_hash or job_hash_for(title, job_text)
    key = persistence.cache_key(rv, jh, "v2", ENGINE_VERSION, CANONICAL_SCHEMA_VERSION, evidence.EVIDENCE_INDEX_VERSION)
    if conn is not None:
        hit = persistence.cache_get(conn, key)
        if hit is not None:
            return {**hit["result"], "index": index}, rv, jh
    if cached_only:
        return None
    state = assess(resume_text, job_text, title, preferences=preferences)
    state["index"] = index
    if conn is not None:
        try:
            persistence.cache_put(conn, key, state["preliminary"]["verdict"], state["preliminary"]["reason"],
                                  {k: v for k, v in state.items() if k != "index"})
        except Exception:  # noqa: BLE001 - a cache write never costs the caller its answer
            pass
    return state, rv, jh
