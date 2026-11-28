"""The one deterministic normalization layer shared by the fit engine and the
canonical candidate profile: skill and technology aliases, job title variants,
and seniority terms.

Fully local, no model call. Everything here is a lookup table plus a few
small regexes, so the same input always gives the same output and a wrong
mapping can be found and fixed by reading a dict.

Two different strengths of equivalence live here on purpose:

* `EXACT_TOKEN_EQUIVALENTS` - single tokens that name exactly the same thing
  (postgres / postgresql). The requirement assessor (`assessment.py`) treats a
  match through one of these as direct evidence, so this table is kept small
  and strict and is the table `assessment.ALIASES` has always been. Changing
  it changes assessment behaviour: bump `schemas.RULE_ASSESSOR_VERSION` if you
  do, so cached fit results are recomputed.
* `SKILL_ALIASES` - the wider display/profile vocabulary ("React.js" -> "react",
  "amazon web services" -> "aws"). Used to normalize a candidate's listed
  skills into canonical names. It never feeds the assessor, so growing it is
  always safe for fit verdicts.
"""

from __future__ import annotations

import re

# --- exact single-token equivalents (the assessor's table) ------------------

# Single-token equivalences only. A multi-word alias ("continuous integration")
# can never match a token set, so phrase aliases do not belong here. Kept small
# and defensible: each pair is a genuine naming variant of the same thing, not
# a "these are kind of similar" guess. Azure does NOT alias to aws on purpose.
# Moved here unchanged from assessment.ALIASES (2026-09-21) so the profile and
# the assessor share one source; assessment.py re-exports it under its old name.
EXACT_TOKEN_EQUIVALENTS: dict[str, set[str]] = {
    "postgres": {"postgresql"}, "postgresql": {"postgres"},
    "js": {"javascript"}, "javascript": {"js"},
    "ts": {"typescript"}, "typescript": {"ts"},
    "k8s": {"kubernetes"}, "kubernetes": {"k8s"},
    "gcp": {"gcloud"}, "gcloud": {"gcp"},
    "ci/cd": {"cicd", "ci", "cd"}, "cicd": {"ci/cd"},
    "golang": {"go"}, "go": {"golang"},
    "postgres_db": set(),
}


# --- wider skill vocabulary (profile normalization) ---------------------------

# canonical name -> variants as they appear on resumes. Matched case-insensitively
# against a whole listed skill after light cleanup (see _clean_skill), never as a
# substring, so "Java" never becomes "javascript" and "R" only matches a skill
# listed as exactly "R".
_SKILL_VARIANTS: dict[str, tuple[str, ...]] = {
    "python": ("python", "python3", "python 3", "py"),
    "javascript": ("javascript", "js", "ecmascript", "es6", "es2015", "vanilla js"),
    "typescript": ("typescript", "ts"),
    "java": ("java", "java 8", "java 11", "java 17", "core java"),
    "c++": ("c++", "cpp", "c plus plus"),
    "c#": ("c#", "csharp", "c sharp"),
    "go": ("go", "golang"),
    "rust": ("rust", "rust lang", "rustlang"),
    "ruby": ("ruby",),
    "php": ("php",),
    "kotlin": ("kotlin",),
    "swift": ("swift",),
    "scala": ("scala",),
    "r": ("r", "r language", "r programming"),
    "sql": ("sql", "ansi sql"),
    "bash": ("bash", "shell", "shell scripting", "bash scripting", "unix shell"),
    "react": ("react", "reactjs", "react.js", "react js"),
    "angular": ("angular", "angularjs", "angular.js", "angular 2+"),
    "vue": ("vue", "vuejs", "vue.js", "vue js"),
    "next.js": ("next.js", "nextjs", "next js"),
    "node.js": ("node", "nodejs", "node.js", "node js"),
    "express": ("express", "expressjs", "express.js"),
    "django": ("django",),
    "flask": ("flask",),
    "fastapi": ("fastapi", "fast api"),
    "spring boot": ("spring boot", "springboot", "spring-boot"),
    "spring": ("spring", "spring framework"),
    ".net": (".net", "dotnet", "dot net", ".net core", "asp.net", "asp.net core"),
    "rails": ("rails", "ruby on rails", "ror"),
    "graphql": ("graphql", "graph ql"),
    "rest apis": ("rest", "rest api", "rest apis", "restful", "restful apis", "restful services"),
    "grpc": ("grpc", "g rpc"),
    "postgresql": ("postgresql", "postgres", "postgre sql", "psql"),
    "mysql": ("mysql", "my sql"),
    "sql server": ("sql server", "mssql", "ms sql", "microsoft sql server"),
    "oracle db": ("oracle", "oracle db", "oracle database"),
    "mongodb": ("mongodb", "mongo", "mongo db"),
    "redis": ("redis",),
    "elasticsearch": ("elasticsearch", "elastic search", "elk", "opensearch"),
    "dynamodb": ("dynamodb", "dynamo db", "dynamo"),
    "cassandra": ("cassandra", "apache cassandra"),
    "snowflake": ("snowflake",),
    "bigquery": ("bigquery", "big query", "google bigquery"),
    "redshift": ("redshift", "amazon redshift", "aws redshift"),
    "kafka": ("kafka", "apache kafka"),
    "rabbitmq": ("rabbitmq", "rabbit mq"),
    "spark": ("spark", "apache spark", "pyspark"),
    "hadoop": ("hadoop", "apache hadoop", "hdfs"),
    "airflow": ("airflow", "apache airflow"),
    "dbt": ("dbt", "data build tool"),
    "aws": ("aws", "amazon web services"),
    "gcp": ("gcp", "google cloud", "google cloud platform", "gcloud"),
    "azure": ("azure", "microsoft azure", "ms azure"),
    "docker": ("docker", "docker compose", "docker-compose", "containers"),
    "kubernetes": ("kubernetes", "k8s", "eks", "gke", "aks"),
    "terraform": ("terraform", "hashicorp terraform"),
    "ansible": ("ansible",),
    "helm": ("helm", "helm charts"),
    "jenkins": ("jenkins",),
    "github actions": ("github actions", "gh actions"),
    "gitlab ci": ("gitlab ci", "gitlab ci/cd", "gitlab-ci"),
    "ci/cd": ("ci/cd", "cicd", "ci cd", "continuous integration", "continuous delivery",
              "continuous deployment", "continuous integration/continuous deployment"),
    "git": ("git", "github", "gitlab", "bitbucket"),
    "linux": ("linux", "unix", "ubuntu", "rhel", "centos"),
    "prometheus": ("prometheus",),
    "grafana": ("grafana",),
    "datadog": ("datadog", "data dog"),
    "machine learning": ("machine learning", "ml"),
    "deep learning": ("deep learning", "dl"),
    "artificial intelligence": ("artificial intelligence", "ai"),
    "nlp": ("nlp", "natural language processing"),
    "computer vision": ("computer vision", "cv (vision)"),
    "llms": ("llm", "llms", "large language models", "large language model"),
    "pytorch": ("pytorch", "torch"),
    "tensorflow": ("tensorflow", "tensor flow", "tf"),
    "scikit-learn": ("scikit-learn", "sklearn", "scikit learn"),
    "pandas": ("pandas",),
    "numpy": ("numpy",),
    "tableau": ("tableau",),
    "power bi": ("power bi", "powerbi", "microsoft power bi"),
    "excel": ("excel", "microsoft excel", "ms excel"),
    "jira": ("jira", "atlassian jira"),
    "agile": ("agile", "agile methodologies", "agile/scrum"),
    "scrum": ("scrum",),
    "microservices": ("microservices", "micro services", "microservice architecture"),
    "html": ("html", "html5"),
    "css": ("css", "css3"),
    "selenium": ("selenium", "selenium webdriver"),
    "salesforce": ("salesforce", "sfdc"),
}

SKILL_ALIASES: dict[str, str] = {}
for _canonical, _variants in _SKILL_VARIANTS.items():
    for _v in (_canonical, *_variants):
        SKILL_ALIASES.setdefault(_v, _canonical)

_SKILL_TRIM_RE = re.compile(r"^[\s\-*•,;:]+|[\s\-*•,;:.]+$")
_SKILL_VERSION_RE = re.compile(r"\s*\((?:[^)]*)\)\s*$")


def _clean_skill(raw: str) -> str:
    s = _SKILL_TRIM_RE.sub("", str(raw or "")).strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def normalize_skill(raw: str) -> str | None:
    """Canonical name for one listed skill, or None when it is not in the
    vocabulary. A trailing parenthetical ("Python (Django, Flask)") is tried
    both with and without, so the lead skill still normalizes."""
    s = _clean_skill(raw)
    if not s:
        return None
    if s in SKILL_ALIASES:
        return SKILL_ALIASES[s]
    bare = _SKILL_VERSION_RE.sub("", s).strip()
    if bare and bare in SKILL_ALIASES:
        return SKILL_ALIASES[bare]
    return None


def split_skill_list(raw: str) -> list[str]:
    """One skills-section string ("Python, Go / Rust; SQL") into items."""
    parts = re.split(r"[,;|/\n•]+", str(raw or ""))
    return [p.strip() for p in parts if p and p.strip()]


# --- job titles ------------------------------------------------------------

# Abbreviations expanded before any other title logic runs. Word bounded.
_TITLE_ABBREV = (
    (r"\bsr\.?(?=\s|$)", "senior"),
    (r"\bsnr\.?(?=\s|$)", "senior"),
    (r"\bjr\.?(?=\s|$)", "junior"),
    (r"\bmgr\.?(?=\s|$)", "manager"),
    (r"\beng\.?(?=\s|$)", "engineer"),
    (r"\bengr\.?(?=\s|$)", "engineer"),
    (r"\bdev\.?(?=\s|$)", "developer"),
    (r"\bswe\b", "software engineer"),
    (r"\bsde\b", "software development engineer"),
    (r"\bsre\b", "site reliability engineer"),
    (r"\bml\b", "machine learning"),
    (r"\bqa\b", "quality assurance"),
    (r"\bvp\b", "vice president"),
    (r"\bpm\b", "product manager"),
)

# Role family -> patterns over the expanded, lowercased title. First match wins,
# so the more specific families come first.
TITLE_FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("engineering manager", (r"engineering manager", r"manager,? (?:software )?engineering", r"head of engineering")),
    ("site reliability engineer", (r"site reliability", r"\bsre\b")),
    ("machine learning engineer", (r"machine learning engineer", r"\bai engineer", r"\bml engineer", r"mlops")),
    ("data scientist", (r"data scientist", r"applied scientist", r"research scientist")),
    ("data engineer", (r"data engineer", r"analytics engineer", r"etl developer", r"big data engineer")),
    ("data analyst", (r"data analyst", r"business intelligence analyst", r"\bbi analyst", r"analytics analyst")),
    ("devops engineer", (r"devops", r"platform engineer", r"infrastructure engineer", r"cloud engineer",
                         r"build (?:and|&) release")),
    ("security engineer", (r"security engineer", r"application security", r"cyber ?security", r"infosec")),
    ("mobile engineer", (r"\bios (?:engineer|developer)", r"android (?:engineer|developer)", r"mobile (?:engineer|developer)")),
    ("frontend engineer", (r"front[- ]?end", r"ui (?:engineer|developer)", r"web developer")),
    ("backend engineer", (r"back[- ]?end", r"api (?:engineer|developer)", r"server[- ]side")),
    ("full stack engineer", (r"full[- ]?stack",)),
    ("quality assurance engineer", (r"quality assurance", r"\bsdet\b", r"test (?:engineer|automation)", r"qa engineer")),
    ("product manager", (r"product manager", r"product owner")),
    ("project manager", (r"project manager", r"program manager", r"delivery manager", r"scrum master")),
    ("designer", (r"designer", r"\bux\b", r"user experience")),
    ("business analyst", (r"business analyst", r"systems analyst")),
    ("software engineer", (r"software (?:development )?engineer", r"software developer", r"programmer",
                           r"application developer", r"\bdeveloper\b", r"\bengineer\b")),
)


def expand_title(title: str) -> str:
    t = " " + re.sub(r"\s+", " ", str(title or "").lower()).strip() + " "
    for pattern, repl in _TITLE_ABBREV:
        t = re.sub(pattern, repl, t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_title(title: str) -> str | None:
    """Canonical role family for a job title, or None when none fits. Seniority
    words are ignored here; see `seniority_of_title`."""
    t = expand_title(title)
    if not t:
        return None
    for family, patterns in TITLE_FAMILIES:
        if any(re.search(p, t) for p in patterns):
            return family
    return None


# --- seniority -------------------------------------------------------------

# Ordered low to high. Title patterns per band are matched against the expanded
# title only (same principle as search.SENIORITY_PATTERNS: a description saying
# "reports to the Director" says nothing about the level of the role).
SENIORITY_LEVELS = ("intern", "junior", "mid", "senior", "staff", "principal", "lead", "manager", "director", "executive")

_SENIORITY_TITLE_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("executive", (r"\bchief\b", r"\bcto\b", r"\bceo\b", r"\bcfo\b", r"\bcoo\b", r"\bcio\b", r"vice president", r"\bsvp\b", r"\bevp\b")),
    ("director", (r"\bdirector\b", r"head of")),
    ("manager", (r"\bmanager\b",)),
    ("principal", (r"\bprincipal\b", r"\bdistinguished\b", r"\bfellow\b", r"\barchitect\b")),
    ("staff", (r"\bstaff\b",)),
    ("lead", (r"\blead\b", r"\btech lead\b", r"\bteam lead\b")),
    ("senior", (r"\bsenior\b",)),
    ("junior", (r"\bjunior\b", r"\bentry[- ]level\b", r"\bassociate\b", r"\bgraduate\b", r"\bnew grad\b")),
    ("intern", (r"\bintern\b", r"\binternship\b", r"\bco-?op\b", r"\bworking student\b")),
)

# Titles like "Product Manager" or "Project Manager" are role names, not a
# people-management level; they must not read as "manager" seniority.
_ROLE_NAME_MANAGER = re.compile(r"\b(product|project|program|account|delivery|marketing|community|content|"
                                r"customer success|success|office|case|social media|release) manager\b")


def seniority_of_title(title: str) -> str | None:
    """Seniority band a title states, or None when it states none (the caller
    decides whether that means "mid")."""
    t = expand_title(title)
    if not t:
        return None
    for band, patterns in _SENIORITY_TITLE_PATTERNS:
        if band == "manager" and _ROLE_NAME_MANAGER.search(t) and not re.search(r"engineering manager", t):
            continue
        if any(re.search(p, t) for p in patterns):
            return band
    return None


def seniority_rank(band: str | None) -> int:
    return SENIORITY_LEVELS.index(band) if band in SENIORITY_LEVELS else -1


def seniority_from_years(years: float | None) -> str | None:
    """A conservative band from total professional years alone. Only used when
    no title states a level, and always labelled as inferred by the caller."""
    if years is None:
        return None
    if years < 2:
        return "junior"
    if years < 5:
        return "mid"
    return "senior"
