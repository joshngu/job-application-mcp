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
YEAR_RANGE_RE = re.compile(
    r"((?:19|20)\d{2})\s*(?:-|–|—|to)\s*((?:19|20)\d{2}|present|current|now)", re.I)
TITLE_WORDS = re.compile(
    r"\b(engineer|developer|scientist|analyst|manager|designer|architect|consultant|"
    r"lead|director|specialist|intern|administrator|researcher|coordinator)\b", re.I)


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


def _years_of_experience(text: str) -> float | None:
    """Union of date ranges found in the resume, in years."""
    this_year = date.today().year
    spans = []
    for start, end in YEAR_RANGE_RE.findall(text):
        s = int(start)
        e = this_year if not end[0].isdigit() else int(end)
        if s <= e <= this_year:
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
    return float(total)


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
        if len(ln) <= 70 and TITLE_WORDS.search(ln):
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
        "location": None,
        "skills": extract_skills(text),
        "past_titles": titles[:8],
        "years_experience": _years_of_experience(text),
        # Preferences: filled by the user/LLM via update_profile.
        "desired_titles": titles[:3],
        "desired_locations": [],
        "remote_ok": True,
        "exclude_keywords": [],
        "work_authorization": None,
        "requires_sponsorship": None,
    }
