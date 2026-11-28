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


def _location_score(job: dict[str, Any], profile: dict[str, Any]) -> float:
    if job.get("remote") and profile.get("remote_ok", True):
        return 1.0
    locs = [l.lower() for l in profile.get("desired_locations") or []]
    jl = (job.get("location") or "").lower()
    if not locs:
        return 0.5  # no preference stated
    return 1.0 if any(l in jl for l in locs) else 0.0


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


def rank(jobs: list[dict[str, Any]], profile: dict[str, Any], *, remote_only: bool = False,
         location_strict: bool = False) -> list[dict[str, Any]]:
    excludes = [k.lower() for k in profile.get("exclude_keywords") or []]
    my_skills = set(profile.get("skills") or [])
    wanted_titles = (profile.get("desired_titles") or []) + (profile.get("past_titles") or [])[:3]

    candidates = []
    for j in jobs:
        hay = f"{j['title']} {j.get('company', '')}".lower()
        if any(k in hay for k in excludes):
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

    scored = []
    for j, v in zip(candidates, vecs[1:]):
        job_skills = set(j["skills"] if j.get("skills") is not None
                         else extract_skills(f"{j['title']}\n{j.get('description') or ''}"))
        matched = sorted(job_skills & my_skills)
        missing = sorted(job_skills - my_skills)
        parts = {
            "text": min(1.0, _cos(me, v) * 2.5),  # raw cosines are small; rescale
            "skills": len(matched) / len(job_skills) if job_skills else 0.3,
            "title": _title_score(j["title"], wanted_titles),
            "location": _location_score(j, profile),
        }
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
            },
        })
    scored.sort(key=lambda s: -s["score"])
    return scored
