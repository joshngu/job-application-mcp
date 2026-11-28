"""Local resume-to-job relevance scoring. No external API needed.

score = 0.40 * text similarity (TF-IDF cosine, resume vs. job)
      + 0.30 * skill coverage (share of the job's recognised skills you have)
      + 0.20 * title match (job title vs. desired/past titles)
      + 0.10 * location fit
then multiplied by a seniority-fit factor. Hard filters drop excluded keywords
and (optionally) non-remote / wrong-location jobs.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from .text import extract_skills, tokenize

WEIGHTS = {"text": 0.40, "skills": 0.30, "title": 0.20, "location": 0.10}
MIN_SAMPLE = 5  # described postings needed before their median stands in for pending ones
# Skill coverage is smoothed toward a typical value: matching the only skill a posting
# mentions ("sales" in a recruiter ad) shouldn't count like matching all ten of an
# engineering posting's. coverage = (matched + PRIOR * WEIGHT) / (found + WEIGHT)
SKILL_PRIOR, SKILL_PRIOR_WEIGHT = 0.3, 3
# Listing placeholders that say nothing about where the job is ("2 Locations").
UNKNOWN_LOCATION_RE = re.compile(r"^\s*(\d+\s+locations?|multiple locations|various)?\s*$", re.I)

SENIOR_RE = re.compile(r"\b(senior|sr\.?|staff|principal|lead|head of|director|vp|manager)\b", re.I)
JUNIOR_RE = re.compile(r"\b(intern|internship|junior|jr\.?|entry[- ]level|new grad|graduate|apprentice)\b", re.I)
YEARS_REQ_RE = re.compile(r"(\d{1,2})\+?\s*(?:-\s*\d{1,2}\s*)?years", re.I)


def _tfidf(docs: list[list[str]]) -> list[dict[str, float]]:
    n = len(docs)
    df = Counter(t for d in docs for t in set(d))
    vecs = []
    for d in docs:
        tf = Counter(d)
        v = {t: (1 + math.log(c)) * math.log((1 + n) / (1 + df[t])) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({t: x / norm for t, x in v.items()})
    return vecs


def _cos(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


def _title_score(title: str, wanted: list[str]) -> float:
    jt = set(tokenize(title))
    if not jt or not wanted:
        return 0.0
    best = 0.0
    for w in wanted:
        wt = set(tokenize(w))
        if wt:
            best = max(best, len(jt & wt) / len(wt))
    return best


# Countries and regions that remote postings restrict themselves to.
COUNTRIES: dict[str, str] = {
    "united states": r"united states", "canada": r"canada",
    "united kingdom": r"united kingdom|great britain|england|scotland",
    "ireland": r"ireland", "germany": r"germany|deutschland", "france": r"france",
    "spain": r"spain", "portugal": r"portugal", "netherlands": r"netherlands",
    "poland": r"poland", "italy": r"italy", "sweden": r"sweden", "switzerland": r"switzerland",
    "india": r"india", "singapore": r"singapore", "japan": r"japan", "australia": r"australia",
    "new zealand": r"new zealand", "mexico": r"mexico", "brazil": r"brazil",
    "argentina": r"argentina", "colombia": r"colombia", "chile": r"chile",
    "israel": r"israel", "philippines": r"philippines", "south africa": r"south africa",
}
REGIONS: dict[str, set[str]] = {
    "europe": {"united kingdom", "ireland", "germany", "france", "spain", "portugal",
               "netherlands", "poland", "italy", "sweden", "switzerland"},
    "emea": {"united kingdom", "ireland", "germany", "france", "spain", "portugal", "netherlands",
             "poland", "italy", "sweden", "switzerland", "israel", "south africa"},
    "latam": {"mexico", "brazil", "argentina", "colombia", "chile"},
    "apac": {"india", "singapore", "japan", "australia", "new zealand", "philippines"},
    "north america": {"united states", "canada", "mexico"},
}
# Abbreviations are case-sensitive so the word "us" in a location doesn't count.
ABBREVIATIONS: dict[str, str] = {
    "united states": r"\bUSA?\b|\bU\.S\.(?:A\.)?", "united kingdom": r"\bUK\b|\bU\.K\.",
}
_COUNTRY_RE = {c: re.compile(rf"\b(?:{rx})\b", re.I) for c, rx in COUNTRIES.items()}  # not "Indiana"
_ABBREV_RE = {c: re.compile(rx) for c, rx in ABBREVIATIONS.items()}
_REGION_RE = {r: re.compile(rf"\b{r}\b|\b{r.replace(' ', '')}\b", re.I) for r in REGIONS}
_REGION_RE["europe"] = re.compile(r"\beurope\b|\bEU\b|\bEEA\b", re.I)
US_STATE_RE = re.compile(r",\s*(?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|"
                         r"O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b")


def countries_in(text: str | None) -> set[str]:
    """Countries a location string names, with regions expanded ("EMEA" -> its countries)."""
    if not text:
        return set()
    found = {c for c, rx in _COUNTRY_RE.items() if rx.search(text)}
    found |= {c for c, rx in _ABBREV_RE.items() if rx.search(text)}
    for region, rx in _REGION_RE.items():
        if rx.search(text):
            found |= REGIONS[region]
    if US_STATE_RE.search(text):
        found.add("united states")
    return found


def user_countries(profile: dict[str, Any]) -> set[str]:
    """Where the candidate can work remotely from: profile 'countries' if set, else
    inferred from their location ("Houston, TX" -> united states)."""
    explicit = profile.get("countries")
    if explicit:
        return {c.lower() for c in explicit} | set().union(*(countries_in(c) for c in explicit))
    return countries_in(profile.get("location"))


def _location_score(job: dict[str, Any], profile: dict[str, Any]) -> float:
    if job.get("remote") and profile.get("remote_ok", True):
        restricted = countries_in(job.get("location"))
        mine = user_countries(profile)
        # "Remote - Argentina" isn't remote for someone in the US.
        if not restricted or not mine or restricted & mine:
            return 1.0
    locs = [l.lower() for l in profile.get("desired_locations") or []]
    jl = (job.get("location") or "").lower()
    if not locs:
        return 0.5  # no preference stated
    if any(l in jl for l in locs):
        return 1.0
    return 0.5 if UNKNOWN_LOCATION_RE.match(jl) else 0.0  # "2 Locations": not known yet


def _median(xs: list[float], default: float) -> float:
    if not xs:
        return default
    s = sorted(xs)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def _seniority_factor(job: dict[str, Any], years: float | None) -> tuple[float, str | None]:
    if years is None:
        return 1.0, None
    title = job.get("title", "")
    m = YEARS_REQ_RE.findall((job.get("description") or "")[:4000])
    req = min((int(x) for x in m if 0 < int(x) < 20), default=None)
    if req is not None and years + 1 < req:
        return 0.7, f"asks for {req}+ yrs, you have ~{years:g}"
    if SENIOR_RE.search(title) and years < 4:
        return 0.75, "senior-level title"
    if JUNIOR_RE.search(title) and years >= 4:
        return 0.6, "junior/intern-level title"
    return 1.0, None


def profile_document(profile: dict[str, Any]) -> str:
    return " ".join([
        profile.get("resume_text", ""),
        " ".join(profile.get("skills") or []) * 2,           # boost explicit skills
        " ".join(profile.get("desired_titles") or []) * 3,   # and target titles
    ])


def exclude_pattern(keywords: list[str]) -> re.Pattern | None:
    """Whole-word match with plural/-ship forms: "intern" hits "Interns" and
    "Internship" but not "International"; "staff" doesn't hit "Staffing"."""
    words = [re.escape(k.strip().lower()) for k in keywords if k and k.strip()]
    if not words:
        return None
    return re.compile(rf"(?<![\w+#])(?:{'|'.join(words)})(?:s|es|ship|ships)?(?![\w+#])", re.I)


def rank(jobs: list[dict[str, Any]], profile: dict[str, Any], *, remote_only: bool = False,
         location_strict: bool = False) -> list[dict[str, Any]]:
    excludes = exclude_pattern(profile.get("exclude_keywords") or [])
    my_skills = set(profile.get("skills") or [])
    wanted_titles = (profile.get("desired_titles") or []) + (profile.get("past_titles") or [])[:3]

    candidates = []
    for j in jobs:
        if excludes and excludes.search(f"{j['title']} {j.get('company', '')}"):
            continue
        if remote_only and not j.get("remote"):
            continue
        if location_strict and _location_score(j, profile) == 0.0:
            continue
        candidates.append(j)
    if not candidates:
        return []

    docs = [tokenize(profile_document(profile))] + [
        tokenize(f"{j['title']} {j['title']} {j.get('description') or ''}") for j in candidates]
    vecs = _tfidf(docs)
    me = vecs[0]

    rows = []
    for j, v in zip(candidates, vecs[1:]):
        job_skills = set(j["skills"] if j.get("skills") is not None
                         else extract_skills(f"{j['title']}\n{j.get('description') or ''}"))
        matched = sorted(job_skills & my_skills)
        parts = {
            "text": min(1.0, _cos(me, v) * 2.5),  # raw cosines are small; rescale
            "skills": (len(matched) + SKILL_PRIOR * SKILL_PRIOR_WEIGHT)
                      / (len(job_skills) + SKILL_PRIOR_WEIGHT),
            "title": _title_score(j["title"], wanted_titles),
            "location": _location_score(j, profile),
        }
        rows.append((j, job_skills, matched, parts))

    # Postings without a description yet (Workday, until get_job fetches it) can't be
    # judged on text or skills. Give them the median of the described postings for
    # those parts instead of zero, so they compete on title and location.
    # A median of a handful of postings is noise; below MIN_SAMPLE use a modest default.
    described = [p for j, _, _, p in rows if j.get("description")]
    enough = len(described) >= MIN_SAMPLE
    typical = {k: _median([p[k] for p in described], default) if enough else default
               for k, default in (("text", 0.3), ("skills", 0.3))}

    scored = []
    for j, job_skills, matched, parts in rows:
        estimated = []
        if not j.get("description"):
            parts.update(typical)
            estimated = ["text", "skills"]
        missing = sorted(job_skills - my_skills)
        factor, seniority_note = _seniority_factor(j, profile.get("years_experience"))
        score = factor * sum(WEIGHTS[k] * parts[k] for k in WEIGHTS)
        scored.append({
            "job_id": j["id"], "score": round(100 * score, 1),
            "title": j["title"], "company": j.get("company"), "location": j.get("location"),
            "remote": bool(j.get("remote")), "source": j["source"], "url": j.get("url"),
            "application_status": j.get("application_status"),
            "why": {
                "components": {k: round(x, 2) for k, x in parts.items()},
                "matched_skills": matched, "missing_skills": missing[:10],
                "seniority_note": seniority_note,
                **({"estimated": estimated} if estimated else {}),
            },
        })
    scored.sort(key=lambda s: -s["score"])
    return scored
