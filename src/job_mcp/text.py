"""Shared text utilities: HTML stripping, tokenizing, skill extraction."""

from __future__ import annotations

import html
import re

# Canonical skill -> regex alternatives. Matching is case-insensitive on word
# boundaries. Extend freely; this is the vocabulary used for both resumes and
# job descriptions so overlap is meaningful.
SKILLS: dict[str, str] = {
    # languages
    "python": r"python", "java": r"java(?!script)", "javascript": r"javascript|\bjs\b",
    "typescript": r"typescript|\bts\b", "go": r"golang|(?<=, )go\b|(?<=/)go\b|\bgo(?=\s*[,/)])", "rust": r"rust",
    "c++": r"c\+\+|cpp", "c#": r"c#|\.net|dotnet", "ruby": r"ruby", "php": r"php",
    "kotlin": r"kotlin", "swift": r"swift", "scala": r"scala", "r": r"(?<=, )r(?=,|\s+and\b)|\br(?= programming| language|/python)",
    "sql": r"sql", "bash": r"bash|shell scripting", "elixir": r"elixir",
    # web / frameworks
    "react": r"react(?:\.js|js)?", "next.js": r"next\.?js", "vue": r"vue(?:\.js)?",
    "angular": r"angular", "node.js": r"node(?:\.js|js)?", "django": r"django",
    "flask": r"flask", "fastapi": r"fastapi", "rails": r"rails|ruby on rails",
    "spring": r"spring boot|spring(?!\s*['’]?\d)(?!\s+(?:semester|term|quarter|break|intern(?:ship)?)\b)", "graphql": r"graphql", "rest": r"rest(?:ful)? api",
    "html/css": r"html|css|tailwind", "react native": r"react native", "flutter": r"flutter",
    # data / ml
    "machine learning": r"machine learning|\bml\b", "deep learning": r"deep learning",
    "pytorch": r"pytorch", "tensorflow": r"tensorflow", "scikit-learn": r"scikit-learn|sklearn",
    "llm": r"llms?|large language models?|generative ai|genai",
    "nlp": r"nlp|natural language processing", "computer vision": r"computer vision",
    "pandas": r"pandas", "numpy": r"numpy", "spark": r"spark|pyspark", "airflow": r"airflow",
    "dbt": r"\bdbt\b", "kafka": r"kafka", "snowflake": r"snowflake", "bigquery": r"bigquery",
    "data engineering": r"data engineering|etl|data pipelines?", "statistics": r"statistics|statistical",
    "tableau": r"tableau", "power bi": r"power bi", "excel": r"excel",
    # infra
    "aws": r"aws|amazon web services", "gcp": r"gcp|google cloud", "azure": r"azure",
    "docker": r"docker", "kubernetes": r"kubernetes|k8s", "terraform": r"terraform",
    "ci/cd": r"ci/cd|github actions|jenkins|circleci", "linux": r"linux",
    "postgresql": r"postgres(?:ql)?", "mysql": r"mysql", "mongodb": r"mongo(?:db)?",
    "redis": r"redis", "elasticsearch": r"elasticsearch|opensearch",
    "microservices": r"microservices?", "distributed systems": r"distributed systems",
    "security": r"security|appsec|infosec", "observability": r"observability|datadog|prometheus|grafana",
    # practice / non-eng
    "agile": r"agile|scrum", "product management": r"product management|product manager",
    "figma": r"figma", "ux": r"\bux\b|user experience|ui/ux", "seo": r"\bseo\b",
    "sales": r"\bsales\b", "marketing": r"marketing", "project management": r"project management",
    "leadership": r"leadership|managed a team|people management", "communication": r"communication skills",
}

# No leading lookbehind: it defeats the regex engine's literal-prefix scan and is
# ~6x slower. The left word boundary is checked in extract_skills instead.
_SKILL_RE = {k: re.compile(rf"(?:{v})(?![\w+#])") for k, v in SKILLS.items()}
_WORDISH = re.compile(r"[\w+#]")

STOPWORDS = set("""
a about above after again against all am an and any are as at be because been before being
below between both but by can could did do does doing down during each few for from further had
has have having he her here hers herself him himself his how i if in into is it its itself just
me more most my myself no nor not now of off on once only or other our ours ourselves out over
own same she should so some such than that the their theirs them themselves then there these they
this those through to too under until up very was we were what when where which while who whom why
will with you your yours yourself yourselves us our also etc e.g ie able work working team teams
role you'll we're we'll including experience strong year years new using use well within across
help join company opportunity looking based must plus preferred required requirements responsibilities
""".split())

_TOKEN_RE = re.compile(r"[a-z][a-z0-9+#./-]{1,}")


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(s)               # Greenhouse double-encodes its HTML
    s = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "\n- ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def tokenize(s: str) -> list[str]:
    return [t.strip("./-") for t in _TOKEN_RE.findall(s.lower())
            if t not in STOPWORDS and len(t.strip("./-")) > 1]


def extract_skills(s: str) -> list[str]:
    low = s.lower()
    found = []
    for k, rx in _SKILL_RE.items():
        for m in rx.finditer(low):
            i = m.start()
            if i == 0 or not _WORDISH.match(low[i - 1]):
                found.append(k)
                break
    return sorted(found)


REMOTE_RE = re.compile(r"\bremote\b|work from home|\bwfh\b|anywhere", re.I)
