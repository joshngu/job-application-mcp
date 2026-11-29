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
# "3+ years of experience", "2–4 years experience", "minimum of 5 years in ...",
# "at least 5 years of work-related experience". Read the whole posting: requirements
# usually sit after a long intro. Company history ("for over 100 years") doesn't count.
YEARS_REQ_RE = re.compile(
    r"(?P<pre>[\w ]{0,20}?)\b(?P<n>\d{1,2})\s*(?P<plus>\+|plus)?\s*"
    r"(?P<range>(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?"
    r"(?:years?|yrs?)\b(?P<post>[^.;\n]{0,60})", re.I)
_REQ_CONTEXT_RE = re.compile(r"experience|exp\b|background|working (with|in)|professional|hands-on|"
                             r"^\W*(?:of\s+)?(?:\w+\s+){0,2}(?:developing|building|designing|managing|"
                             r"leading|working|programming|coding)", re.I)
_REQ_PREFIX_RE = re.compile(r"at least|minimum|min\.?|requires?|required", re.I)
_NOT_REQ_RE = re.compile(r"\b(over|for|last|next|past|than|nearly|almost|age|aged)\s*$", re.I)
# "Preferred Qualifications: 7+ years ..." raises the bar for nobody.
_PREFERRED_RE = re.compile(r"prefer|nice to have|nice-to-have|bonus|ideally|desired|a plus", re.I)
_PREFERRED_TAIL_RE = re.compile(r"(?:is|are|would be|a)\s+(?:a\s+)?(?:plus|bonus|nice to have)\b|"
                                r"\(?preferred\)?\W*$", re.I)
_REQUIRED_HEADING_RE = re.compile(r"(?<!preferred )(?<!desired )(?:required|requirements|minimum|basic qualifications|must have|"
                                  r"what you need|what you.ll bring|what we look for|looking for|"
                                  r"(?<!preferred )(?<!desired )(?<!bonus )qualifications)", re.I)


def _preferred(description: str, start: int) -> bool:
    """Whether the text at `start` sits under a 'preferred' heading or line."""
    line_start = description.rfind("\n", 0, start) + 1
    line_end = description.find("\n", start)
    line = description[line_start:line_end if line_end != -1 else None]
    # "Preferred: 7+ years ...", "6+ years in banking is a plus"; not "..., preferably using React"
    if _PREFERRED_RE.search(description[line_start:start]) or _PREFERRED_TAIL_RE.search(line):
        return True
    before = description[max(0, start - 600):line_start]
    pref = [m.end() for m in _PREFERRED_RE.finditer(before)]
    req = [m.end() for m in _REQUIRED_HEADING_RE.finditer(before)]
    return bool(pref) and (not req or pref[-1] > req[-1])


def required_years(description: str | None) -> int | None:
    """The years of experience a posting requires: the largest figure among its required
    qualifications (it asks for all of them), ignoring preferred ones. None if unstated."""
    d = description or ""
    found = []
    for m in YEARS_REQ_RE.finditer(d):
        n, pre, post = int(m["n"]), m["pre"], m["post"]
        if not 0 < n < 20 or _NOT_REQ_RE.search(pre):
            continue
        # "3+ years" / "2-4 years" read as requirements on their own; a bare "5 years"
        # needs context ("of experience", "at least").
        if (m["plus"] or m["range"] or _REQ_CONTEXT_RE.search(post)
                or _REQ_PREFIX_RE.search(pre)) and not _preferred(d, m.start("n")):
            found.append(n)
    return max(found, default=None)


# Graduation windows: "graduating between December 2026 and June 2027", "Class of 2027",
# "expected graduation date of May 2028".
_GRAD_CONTEXT_RE = re.compile(r"[^.\n]{0,120}\b(graduat\w*|class of|degree (completion|conferral))"
                              r"[^.\n]{0,120}", re.I)
_YEAR_RE = re.compile(r"\b(20[2-3]\d)\b")


def graduation_fit(description: str | None, grad_year: int | None) -> tuple[float, str | None]:
    """Whether the posting's graduation window includes the candidate's year."""
    if not grad_year or not description:
        return 1.0, None
    years = {int(y) for m in _GRAD_CONTEXT_RE.finditer(description) for y in _YEAR_RE.findall(m[0])}
    if not years:
        return 1.0, None
    if min(years) <= grad_year <= max(years):
        return 1.0, f"graduation window fits ({grad_year})"
    window = "/".join(str(y) for y in sorted(years))
    return 0.5, f"asks for {window} graduates, you graduate {grad_year}"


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
    "belgium": r"belgium", "finland": r"finland", "norway": r"norway", "denmark": r"denmark",
    "austria": r"austria", "czech republic": r"czech(?:ia| republic)", "romania": r"romania",
    "greece": r"greece", "hungary": r"hungary", "estonia": r"estonia", "lithuania": r"lithuania",
    "serbia": r"serbia", "ukraine": r"ukraine", "turkey": r"turkey|t[üu]rkiye",
    "united arab emirates": r"united arab emirates|dubai", "china": r"china", "taiwan": r"taiwan",
    "hong kong": r"hong kong", "south korea": r"south korea|korea", "vietnam": r"vietnam",
    "indonesia": r"indonesia", "malaysia": r"malaysia", "thailand": r"thailand",
    "pakistan": r"pakistan", "egypt": r"egypt", "nigeria": r"nigeria", "kenya": r"kenya",
    "peru": r"peru", "costa rica": r"costa rica", "uruguay": r"uruguay",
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


_STATE_ABBR_RE = re.compile(r",\s*([A-Z]{2})\b")


# Big US cities that postings often list without a state ("Austin", "Remote - Austin Metro").
CITY_STATES: dict[str, str] = {
    "houston": "Texas", "austin": "Texas", "dallas": "Texas", "san antonio": "Texas",
    "fort worth": "Texas", "plano": "Texas", "irving": "Texas", "frisco": "Texas",
    "the woodlands": "Texas", "sugar land": "Texas", "el paso": "Texas",
    "new york": "New York", "nyc": "New York", "manhattan": "New York", "brooklyn": "New York",
    "san francisco": "California", "los angeles": "California", "san diego": "California",
    "san jose": "California", "palo alto": "California", "mountain view": "California",
    "menlo park": "California", "sunnyvale": "California", "oakland": "California",
    "seattle": "Washington", "bellevue": "Washington", "redmond": "Washington",
    "chicago": "Illinois", "boston": "Massachusetts",
    "denver": "Colorado", "boulder": "Colorado", "atlanta": "Georgia", "miami": "Florida",
    "tampa": "Florida", "orlando": "Florida", "phoenix": "Arizona", "philadelphia": "Pennsylvania",
    "pittsburgh": "Pennsylvania", "charlotte": "North Carolina", "raleigh": "North Carolina",
    "nashville": "Tennessee", "portland": "Oregon", "salt lake city": "Utah",
    "minneapolis": "Minnesota", "detroit": "Michigan", "columbus": "Ohio",
    "washington dc": "District of Columbia", "washington, d.c.": "District of Columbia",
    "stamford": "Connecticut", "jersey city": "New Jersey",
}
_CITY_RE = re.compile(r"\b(" + "|".join(re.escape(c) for c in sorted(CITY_STATES, key=len, reverse=True))
                      + r")\b", re.I)


def _with_state_names(location: str) -> str:
    """'Dallas, TX' -> 'Dallas, TX (Texas)' and 'Austin' -> 'Austin (Texas)', so a
    'texas' preference matches them."""
    from .apply import US_STATES
    names = [US_STATES[a] for a in _STATE_ABBR_RE.findall(location) if a in US_STATES]
    names += [CITY_STATES[c.lower()] for c in _CITY_RE.findall(location)]
    names = [n for n in dict.fromkeys(names) if n.lower() not in location.lower()]
    return f"{location} ({', '.join(names)})" if names else location


def _place_re(place: str) -> re.Pattern:
    """Whole-word match, so a 'TX' preference doesn't hit inside another word."""
    return re.compile(rf"(?<![a-z]){re.escape(place.strip().lower())}(?![a-z])")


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
    jl = _with_state_names(job.get("location") or "").lower()
    if not locs:
        return 0.5  # no preference stated
    if any(_place_re(l).search(jl) for l in locs if l.strip()):
        return 1.0
    return 0.5 if UNKNOWN_LOCATION_RE.match(jl) else 0.0  # "2 Locations": not known yet


def _median(xs: list[float], default: float) -> float:
    if not xs:
        return default
    s = sorted(xs)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def _seniority_factor(job: dict[str, Any], years: float | None) -> tuple[float, str | None]:
    title = job.get("title", "")
    req = required_years(job.get("description"))
    if years is None:
        # No experience on file: still say what the posting asks for.
        return 1.0, (f"asks for {req}+ yrs (your experience isn't in the profile)" if req else None)
    if req is not None and years + 1 < req:
        # The bigger the gap, the less likely: 3 years short ~0.7, 8+ years short 0.3.
        gap = req - years
        return max(0.3, round(1 - 0.1 * gap, 2)), f"asks for {req}+ yrs, you have ~{years:g}"
    if req is not None and years < req:
        return 1.0, f"asks for {req}+ yrs, you have ~{years:g} (close)"
    if SENIOR_RE.search(title) and years < 4:
        return (0.5 if years < 2 else 0.75), "senior-level title"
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


def graduation_year(profile: dict[str, Any]) -> int | None:
    m = _YEAR_RE.search(str(profile.get("graduation_date") or ""))
    return int(m[1]) if m else None


def _job_doc(j: dict[str, Any]) -> list[str]:
    return tokenize(f"{j['title']} {j['title']} {j.get('description') or ''}")


def rank(jobs: list[dict[str, Any]], profile: dict[str, Any], *, remote_only: bool = False,
         location_strict: bool = False,
         corpus: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Score `jobs`. `corpus` (other stored postings) only informs word weights: scoring
    one posting on its own would weigh every shared word as zero."""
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

    ids = {j["id"] for j in candidates}
    extra = [_job_doc(j) for j in corpus or [] if j.get("id") not in ids and j.get("description")]
    docs = [tokenize(profile_document(profile))] + [_job_doc(j) for j in candidates]
    vecs = _tfidf(docs + extra)[:len(docs)]
    me = vecs[0]
    grad_year = graduation_year(profile)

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
        grad_factor, grad_note = graduation_fit(j.get("description"), grad_year)
        score = factor * grad_factor * sum(WEIGHTS[k] * parts[k] for k in WEIGHTS)
        scored.append({
            "job_id": j["id"], "score": round(100 * score, 1),
            "title": j["title"], "company": j.get("company"), "location": j.get("location"),
            "remote": bool(j.get("remote")), "source": j["source"], "url": j.get("url"),
            "application_status": j.get("application_status"),
            "why": {
                "components": {k: round(x, 2) for k, x in parts.items()},
                "matched_skills": matched, "missing_skills": missing[:10],
                "seniority_note": seniority_note,
                **({"graduation_note": grad_note} if grad_note else {}),
                **({"estimated": estimated} if estimated else {}),
            },
        })
    scored.sort(key=lambda s: -s["score"])
    return scored
