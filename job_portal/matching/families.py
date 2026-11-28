"""Job families and seniority, for the v2 fit engine and fit aware ranking.

A family is what a person does all day ("backend engineering", "nursing",
"procurement"). Two families are compatible when someone could credibly move
between them with the evidence a resume usually carries. Detection is by title
first (the strongest statement of what a job is) and only then by a few body
phrases; a title that says nothing recognisable gives "other", which is never
treated as a mismatch on its own.

Compatibility, 0 to 1:
  1.0  same family
  0.8  same group (all hands-on software engineering families)
  0.4  adjacent (software to engineering management, data science to ML, ...)
  0.0  unrelated (software engineering to nursing, sales, procurement, ...)
"""

from __future__ import annotations

import re

from . import normalize

# family -> (group, title patterns). First match wins, so specific families come
# before broad ones. Patterns run on the expanded, lowercased title.
FAMILIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("engineering_management", "eng_mgmt", (r"engineering manager", r"manager,? (?:software )?engineering",
                                            r"head of engineering", r"director of engineering", r"vp,? engineering",
                                            r"vice president,? engineering", r"software development manager",
                                            r"manager,? software development", r"\bcto\b")),
    ("security_engineering", "software", (r"security engineer", r"application security", r"appsec", r"cyber ?security engineer",
                                          r"detection engineer", r"penetration tester")),
    ("sre_devops", "software", (r"site reliability", r"\bdevops\b", r"platform engineer", r"infrastructure engineer",
                                r"cloud engineer", r"build (?:and|&) release", r"release engineer")),
    ("ml_ai_engineering", "software", (r"machine learning engineer", r"\bai engineer", r"ai systems engineer",
                                       r"\bml engineer", r"mlops", r"deep learning engineer", r"llm engineer",
                                       r"applied ai", r"ai engineering", r"forward deploy\w* (?:ai )?engineer")),
    ("data_engineering", "software", (r"data engineer", r"analytics engineer", r"etl developer", r"big data engineer",
                                      r"data platform engineer")),
    ("mobile_engineering", "software", (r"\bios (?:engineer|developer)", r"android (?:engineer|developer)",
                                        r"mobile (?:engineer|developer)")),
    ("frontend_engineering", "software", (r"front[- ]?end", r"\bui (?:engineer|developer)", r"web developer")),
    ("backend_engineering", "software", (r"back[- ]?end", r"api (?:engineer|developer)", r"server[- ]side",
                                         r"distributed systems engineer")),
    ("fullstack_engineering", "software", (r"full[- ]?stack",)),
    ("qa_engineering", "software", (r"quality assurance engineer", r"\bsdet\b", r"test automation", r"qa engineer",
                                    r"software quality engineer", r"quality engineer")),
    ("embedded_hardware", "hardware", (r"embedded", r"firmware", r"\bfpga\b", r"field programmable gate array",
                                       r"hardware engineer", r"asic", r"electrical engineer", r"rf engineer")),
    ("network_engineering", "infra", (r"network engineer", r"network architect", r"network administrator")),
    ("it_support", "infra", (r"\bit specialist", r"\bit support", r"help ?desk", r"desktop support", r"it systems engineer",
                             r"systems administrator", r"it administrator", r"it technician")),
    ("data_science", "data", (r"data scientist", r"applied scientist", r"research scientist", r"quantitative researcher",
                              r"machine learning scientist")),
    ("data_analysis", "data", (r"data analyst", r"business intelligence", r"\bbi analyst", r"analytics analyst",
                               r"reporting analyst", r"trading analytics")),
    ("software_engineering", "software", (r"software (?:development )?engineer", r"software developer", r"programmer",
                                          r"application developer", r"developer\b", r"\bswe\b",
                                          r"solutions engineer", r"production software", r"systems engineer")),
    ("product_management", "product", (r"product manager", r"product owner", r"product lead", r"group product manager",
                                       r"head of product", r"director of product")),
    ("project_program_management", "pm", (r"project manager", r"program manager", r"delivery manager", r"scrum master",
                                          r"technical project manager", r"project coordinator")),
    ("design", "design", (r"designer", r"\bux\b", r"user experience", r"\bui/ux\b", r"design lead")),
    ("sales", "go_to_market", (r"account executive", r"sales", r"business development", r"\bsdr\b", r"\bbdr\b",
                               r"account manager", r"customer success manager", r"partnerships")),
    ("marketing", "go_to_market", (r"marketing", r"growth manager", r"content (?:writer|manager|strategist)", r"\bseo\b",
                                   r"brand manager", r"communications manager", r"social media")),
    ("customer_support", "support", (r"customer support", r"customer service", r"support specialist", r"call center",
                                     r"client services")),
    ("recruiting_hr", "people", (r"recruit", r"talent acquisition", r"human resources", r"\bhr\b", r"people partner",
                                 r"payroll")),
    ("finance_accounting", "finance", (r"accountant", r"accounting", r"controller", r"\bcpa\b", r"auditor", r"treasury",
                                       r"financial analyst", r"bookkeep", r"tax (?:manager|associate|analyst)", r"finance manager",
                                       r"accounts (?:payable|receivable)", r"billing specialist", r"\btax\b")),
    ("procurement_operations", "operations", (r"procurement", r"purchasing", r"buyer\b", r"supply chain", r"sourcing",
                                              r"operations manager", r"materials manager", r"logistics manager",
                                              r"inventory", r"operations coordinator", r"operations associate", r"safety manager",
                                              r"\behs\b", r"environmental health", r"facilities", r"production (?:worker|associate|supervisor)",
                                              r"packag", r"assembler", r"machine operator")),
    ("physical_engineering", "engineering_physical", (r"civil engineer", r"mechanical engineer", r"manufacturing engineer",
                                                       r"structural engineer", r"chemical engineer", r"process engineer",
                                                       r"industrial engineer", r"environmental engineer", r"project engineer",
                                                       r"construction manager", r"estimator", r"drafter", r"cad designer")),
    ("science_lab", "science", (r"\bscientist\b", r"chemist", r"biologist", r"laboratory", r"\blab (?:technician|assistant)",
                                r"research associate", r"microbiolog")),
    ("media_content", "media", (r"\beditor\b", r"journalist", r"reporter", r"producer", r"filmmaker", r"\bvideo\b",
                                r"photographer", r"copywriter", r"writer\b")),
    ("social_services", "healthcare", (r"direct support professional", r"case manager", r"social worker", r"counselor",
                                       r"employment specialist", r"youth (?:worker|mentor)", r"mentorship")),
    ("healthcare_clinical", "healthcare", (r"\bnurse\b", r"nursing", r"\brn\b", r"\blpn\b", r"physician", r"pharmacist",
                                           r"pharmacy", r"therapist", r"medical assistant", r"clinical", r"caregiver",
                                           r"dental", r"patient", r"health aide", r"behavior technician", r"\bbcba\b")),
    ("legal", "legal", (r"attorney", r"paralegal", r"counsel", r"lawyer", r"legal assistant", r"compliance officer")),
    ("education", "education", (r"teacher", r"tutor", r"instructor", r"professor", r"educator", r"teaching")),
    ("logistics_driving_warehouse", "trades", (r"driver", r"warehouse", r"forklift", r"delivery associate", r"courier",
                                               r"shag truck", r"yard jockey", r"material handler")),
    ("skilled_trades", "trades", (r"electrician", r"plumber", r"technician", r"mechanic", r"welder", r"hvac",
                                  r"machinist", r"carpenter", r"installer", r"maintenance")),
    ("admin_office", "admin", (r"administrative assistant", r"executive assistant", r"office manager", r"receptionist",
                               r"coordinator\b", r"clerk", r"data entry")),
    ("hospitality_retail", "service", (r"barista", r"cashier", r"server\b", r"cook\b", r"chef", r"retail", r"store associate",
                                       r"sales associate", r"hospitality", r"volunteer", r"janitor", r"custodian", r"cleaner",
                                       r"housekeep", r"\bfloater\b", r"guest experience", r"market manager")),
)

_COMPILED = tuple((fam, grp, tuple(re.compile(p) for p in pats)) for fam, grp, pats in FAMILIES)
GROUP_OF = {fam: grp for fam, grp, _ in FAMILIES}
GROUP_OF["other"] = "other"

# Adjacent groups/families that someone can move between with partial evidence.
_ADJACENT = {
    frozenset({"software", "eng_mgmt"}), frozenset({"software", "hardware"}), frozenset({"software", "infra"}),
    frozenset({"software", "data"}), frozenset({"data", "eng_mgmt"}), frozenset({"infra", "hardware"}),
    frozenset({"product", "pm"}), frozenset({"software", "pm"}), frozenset({"product", "design"}),
    frozenset({"go_to_market", "support"}), frozenset({"operations", "admin"}), frozenset({"finance", "operations"}),
    frozenset({"software", "product"}),
}
# Groups whose work needs a specific license or training: a person from any
# other group is a clear profession mismatch, never a stretch.
REGULATED_GROUPS = frozenset({"healthcare", "legal", "education", "trades", "finance", "engineering_physical"})


def family_of_title(title: str) -> str:
    t = normalize.expand_title(title)
    if not t:
        return "other"
    for fam, _grp, pats in _COMPILED:
        if any(p.search(t) for p in pats):
            return fam
    return "other"


def group(family: str) -> str:
    return GROUP_OF.get(family, "other")


def compatibility(job_family: str, candidate_families: set[str]) -> float:
    """How credible it is for this candidate (by the families their roles show)
    to do this job. Unknown on either side is neutral (0.5), never a mismatch."""
    if job_family == "other" or not candidate_families or candidate_families == {"other"}:
        return 0.5
    best = 0.0
    jg = group(job_family)
    for cf in candidate_families:
        if cf == "other":
            continue
        cg = group(cf)
        if cf == job_family:
            best = max(best, 1.0)
        elif cg == jg:
            best = max(best, 0.8)
        elif frozenset({cg, jg}) in _ADJACENT:
            best = max(best, 0.4)
    return best


def clear_profession_mismatch(job_family: str, candidate_families: set[str]) -> bool:
    """True only when both sides are recognised and nothing connects them, and
    the job is in a group that needs its own training, or the candidate has no
    role at all near it. This is a POSSIBLE hard conflict: it still needs
    verification before a final not_fit."""
    known = {f for f in candidate_families if f != "other"}
    if job_family == "other" or not known:
        return False
    return compatibility(job_family, known) == 0.0


# --- seniority -----------------------------------------------------------

LEVEL_RANK = {"intern": 0, "junior": 1, "mid": 2, "senior": 3, "staff": 4, "lead": 4, "principal": 5,
              "manager": 4, "director": 6, "executive": 7}


_TECH_GROUPS = frozenset({"software", "hardware", "infra", "data", "eng_mgmt"})


def job_level(title: str) -> str:
    """Seniority a title states. "Staff" is a senior engineering level but an
    entry level in accounting and many other fields ("Staff Accountant")."""
    level = normalize.seniority_of_title(title) or "mid"
    if level == "staff" and group(family_of_title(title)) not in _TECH_GROUPS:
        return "mid"
    return level


def candidate_level(years: float | None, titles: list[str]) -> str:
    """From dated professional experience first (what the resume supports). A
    level the MOST RECENT title states can lower it (a current "Junior" role),
    never an old one. Callers pass titles most recent first."""
    stated = [normalize.seniority_of_title(t) for t in titles[:1]]
    stated = [s for s in stated if s and s != "intern"]
    by_title = max(stated, key=lambda s: LEVEL_RANK[s]) if stated else None
    if years is None:
        return by_title or "mid"
    by_years = "junior" if years < 2 else "mid" if years < 5 else "senior" if years < 9 else "staff"
    if by_title and LEVEL_RANK[by_title] < LEVEL_RANK[by_years]:
        return by_title
    return by_years


def seniority_gap(job_title: str, cand_years: float | None, cand_titles: list[str]) -> int:
    """Levels the job sits above the candidate (negative: below)."""
    return LEVEL_RANK[job_level(job_title)] - LEVEL_RANK[candidate_level(cand_years, cand_titles)]


def seniority_score(gap: int) -> float:
    if gap <= 0:
        return 1.0 if gap >= -2 else 0.7          # far below is odd but not a blocker
    return {1: 0.75, 2: 0.4}.get(gap, 0.1)
