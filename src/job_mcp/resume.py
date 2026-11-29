"""Resume loading and heuristic parsing.

The parse is intentionally heuristic: the MCP client (an LLM) sees the raw text
too and is expected to correct the profile with `update_profile`.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

from .text import extract_skills

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
URL_RE = re.compile(r"(?:https?://)?(?:www\.)?[\w-]+\.[a-z]{2,}(?:/[\w\-./?=&%#]*)?", re.I)
TITLE_WORDS = re.compile(
    r"\b(engineer|developer|scientist|analyst|manager|designer|architect|consultant|"
    r"lead|director|specialist|intern|administrator|researcher|coordinator|"
    r"founder|co-founder|instructor)\b", re.I)


def extract_text(path: str | Path) -> str:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Resume not found: {p}")
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(p).pages)
    if suffix == ".docx":
        import docx
        d = docx.Document(str(p))
        parts = [para.text for para in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(parts)
    return p.read_text(encoding="utf-8", errors="ignore")


_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"


def _date_point(p: str) -> str:
    """'May 2026', '05/2026' or '2026', with named groups {p}m / {p}n / {p}y."""
    return rf"(?:(?P<{p}m>{_MONTH})\s+|(?P<{p}n>\d{{1,2}})/)?(?P<{p}y>(?:19|20)\d{{2}})"


DATE_RANGE_RE = re.compile(
    _date_point("s") + r"\s*(?:-|–|—|to)\s*(?:" + _date_point("e") +
    r"|(?P<now>present|current|now))", re.I)
# Dates under these headings are schooling or side projects, not work history.
NON_WORK_HEADINGS = re.compile(
    r"^(education|projects?|personal projects|academic projects|relevant coursework|"
    r"coursework|certifications?|awards|honors)\b", re.I)
HEADING_RE = re.compile(r"^[A-Z][A-Z &/,-]{2,40}$")


def _work_text(text: str) -> str:
    """Drop the sections whose dates aren't employment."""
    keep, skipping = [], False
    for ln in text.splitlines():
        s = ln.strip()
        if HEADING_RE.match(s):
            skipping = bool(NON_WORK_HEADINGS.match(s))
        if not skipping:
            keep.append(ln)
    return "\n".join(keep)


def _month_index(m: re.Match, side: str, *, end: bool) -> int | None:
    y = int(m.group(side + "y"))
    if m.group(side + "m"):
        mon = _MONTHS.get(m.group(side + "m")[:3].lower())
    elif m.group(side + "n"):
        mon = int(m.group(side + "n"))
    else:
        return y * 12  # year only, both ends at January: "2019 - 2022" is 3 years
    if not mon or not 1 <= mon <= 12:
        return None
    # Month ranges are inclusive: "Jan 2026 - May 2026" is five months.
    return y * 12 + (mon - 1) + (1 if end else 0)


def _years_of_experience(text: str) -> float | None:
    """Union of employment date ranges, in years (to one decimal)."""
    today = date.today()
    now_idx = today.year * 12 + today.month  # through the current month
    spans = []
    for m in DATE_RANGE_RE.finditer(_work_text(text)):
        s = _month_index(m, "s", end=False)
        e = now_idx if m.group("now") else _month_index(m, "e", end=True)
        if s is not None and e is not None and s < e <= now_idx:
            spans.append((s, e))
    if not spans:
        return None
    spans.sort()
    total, (cs, ce) = 0, spans[0]
    for s, e in spans[1:]:
        if s <= ce:
            ce = max(ce, e)
        else:
            total += ce - cs
            cs, ce = s, e
    total += ce - cs
    return round(total / 12, 1)


def _current_company(text: str) -> str | None:
    """Employer of the first work entry dated "- Present" (projects and school excluded).
    Handles "Acme Corp      Sept 2026 - Present" and "Engineer - Acme Corp" above a date line."""
    lines = [ln.strip() for ln in _work_text(text).splitlines()]
    for i, ln in enumerate(lines):
        m = DATE_RANGE_RE.search(ln)
        if not m or not m.group("now"):
            continue
        before = re.sub(r"[\s|,–—-]+$", "", ln[:m.start()]).strip()
        candidate = before or next((lines[j] for j in range(i - 1, -1, -1) if lines[j]), "")
        parts = [p.strip() for p in re.split(r"\s+(?:-|–|—|at|@|\|)\s+|\s{3,}", candidate) if p.strip()]
        employer = [p for p in parts if not TITLE_WORDS.search(p)]
        if employer:
            return employer[0]
    return None


_SEASON_MONTH = {"spring": 5, "summer": 8, "fall": 12, "autumn": 12, "winter": 12}
GRADUATION_RE = re.compile(
    r"(?:expected\s+(?:graduation(?:\s+date)?\s*:?\s*)?|graduat(?:ion|ing)(?:\s+date)?\s*:?\s*|"
    r"anticipated\s*:?\s*|class of\s+)"
    rf"(?:(?P<season>spring|summer|fall|autumn|winter)\s+|(?P<month>{_MONTH})\s+|(?P<num>\d{{1,2}})/)?"
    r"(?P<year>20\d{2})", re.I)


def _graduation_date(text: str) -> str | None:
    """'Expected Graduation: Spring 2027' -> '2027-05' (seasons map to the usual month)."""
    m = GRADUATION_RE.search(text)
    if not m:
        return None
    if m["season"]:
        month = _SEASON_MONTH[m["season"].lower()]
    elif m["month"]:
        month = _MONTHS[m["month"][:3].lower()]
    elif m["num"] and 1 <= int(m["num"]) <= 12:
        month = int(m["num"])
    else:
        month = 5
    return f"{m['year']}-{month:02d}"


def parse_resume(text: str) -> dict[str, Any]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    email = EMAIL_RE.search(text)
    phone = PHONE_RE.search(text)
    urls = [u for u in URL_RE.findall(text) if "@" not in u]
    linkedin = next((u for u in urls if "linkedin.com" in u.lower()), None)
    github = next((u for u in urls if "github.com" in u.lower()), None)

    # Name: first short line without digits/@ that looks like 2-4 capitalized words.
    name = None
    for ln in lines[:5]:
        words = ln.split()
        if 2 <= len(words) <= 4 and not re.search(r"[\d@|/]", ln) and all(w[0].isupper() for w in words):
            name = ln
            break

    # Titles: short lines containing a title word (likely job headings).
    titles: list[str] = []
    for ln in lines:
        # PDF layouts right-align location/dates after a run of spaces: "Founder      Houston, TX"
        ln = re.split(r"\s{3,}|\t", ln)[0].strip()
        if len(ln) <= 70 and TITLE_WORDS.search(ln) and not ln.startswith(("●", "•", "-", "*")):
            t = re.split(r"\s+(?:at|@|-|–|—|\||,)\s+", ln)[0].strip()
            if t and t.lower() not in (x.lower() for x in titles):
                titles.append(t)
    first, _, last = (name or "").partition(" ")

    return {
        "name": name,
        "first_name": first or None,
        "last_name": last.split()[-1] if last else None,
        "email": email.group(0) if email else None,
        "phone": phone.group(0) if phone else None,
        "linkedin": linkedin,
        "github": github,
        "website": None,
        "current_company": _current_company(text),
        "location": None,
        "skills": extract_skills(text),
        "past_titles": titles[:8],
        "years_experience": _years_of_experience(text),
        "graduation_date": _graduation_date(text),  # YYYY-MM; checked against postings' windows
        # Preferences: filled by the user/LLM via update_profile.
        "desired_titles": titles[:3],
        "desired_locations": [],
        "remote_ok": True,
        "exclude_keywords": [],
        "work_authorization": None,
        "requires_sponsorship": None,
    }
