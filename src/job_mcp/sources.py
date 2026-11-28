"""Job sources. All use public, unauthenticated job-board APIs.

Each fetcher returns normalized job dicts with keys matching db.JOB_FIELDS.
Applying is supported (via browser form filling) for greenhouse, lever and
ashby. Remotive jobs link out to arbitrary sites and are apply-manually.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from .text import REMOTE_RE, strip_html

log = logging.getLogger(__name__)
TIMEOUT = httpx.Timeout(20.0)
HEADERS = {"User-Agent": "job-application-mcp/0.1"}

Job = dict[str, Any]


def _is_remote(*parts: str | None) -> bool:
    return any(p and REMOTE_RE.search(p) for p in parts)


async def fetch_greenhouse(client: httpx.AsyncClient, token: str) -> list[Job]:
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
                         params={"content": "true"})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        loc = (j.get("location") or {}).get("name")
        desc = strip_html(j.get("content"))
        out.append({
            "id": f"greenhouse:{token}:{j['id']}", "source": "greenhouse", "company": token,
            "title": j.get("title", ""), "location": loc, "remote": _is_remote(loc, j.get("title")),
            "url": j.get("absolute_url"),
            # Embed form renders even when the company redirects its board to its own site.
            "apply_url": f"https://boards.greenhouse.io/embed/job_app?for={token}&token={j['id']}",
            "description": desc, "posted_at": j.get("first_published") or j.get("updated_at"),
        })
    return out


async def fetch_lever(client: httpx.AsyncClient, token: str) -> list[Job]:
    r = await client.get(f"https://api.lever.co/v0/postings/{token}", params={"mode": "json"})
    r.raise_for_status()
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        sections = "\n\n".join(
            f"{s.get('text', '')}\n{strip_html(s.get('content'))}" for s in j.get("lists") or [])
        desc = "\n\n".join(filter(None, [j.get("descriptionPlain"), sections, j.get("additionalPlain")]))
        created = j.get("createdAt")
        out.append({
            "id": f"lever:{token}:{j['id']}", "source": "lever", "company": token,
            "title": j.get("text", ""), "location": loc,
            "remote": j.get("workplaceType") == "remote" or _is_remote(loc),
            "url": j.get("hostedUrl"), "apply_url": j.get("applyUrl") or f"{j.get('hostedUrl')}/apply",
            "description": desc,
            "posted_at": datetime.fromtimestamp(created / 1000, timezone.utc).isoformat() if created else None,
        })
    return out


async def fetch_ashby(client: httpx.AsyncClient, token: str) -> list[Job]:
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}",
                         params={"includeCompensation": "true"})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location")
        comp = (j.get("compensation") or {}).get("compensationTierSummary")
        desc = j.get("descriptionPlain") or strip_html(j.get("descriptionHtml"))
        if comp:
            desc = f"Compensation: {comp}\n\n{desc}"
        job_url = j.get("jobUrl") or f"https://jobs.ashbyhq.com/{token}/{j['id']}"
        out.append({
            "id": f"ashby:{token}:{j['id']}", "source": "ashby", "company": token,
            "title": j.get("title", ""), "location": loc,
            "remote": bool(j.get("isRemote")) or j.get("workplaceType") == "Remote" or _is_remote(loc),
            "url": job_url, "apply_url": j.get("applyUrl") or f"{job_url}/application",
            "description": desc, "posted_at": j.get("publishedAt"),
        })
    return out


async def fetch_remotive(client: httpx.AsyncClient, query: str, limit: int = 100) -> list[Job]:
    r = await client.get("https://remotive.com/api/remote-jobs",
                         params={"search": query, "limit": limit})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": f"remotive:{j['id']}", "source": "remotive",
            "company": j.get("company_name", ""), "title": j.get("title", ""),
            "location": j.get("candidate_required_location"), "remote": True,
            "url": j.get("url"), "apply_url": j.get("url"),
            "description": strip_html(j.get("description")), "posted_at": j.get("publication_date"),
        })
    return out


BOARD_FETCHERS: dict[str, Callable[[httpx.AsyncClient, str], Awaitable[list[Job]]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
}
APPLYABLE_SOURCES = set(BOARD_FETCHERS)


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)


async def fetch_boards(boards: list[tuple[str, str]], concurrency: int = 8
                       ) -> tuple[dict[tuple[str, str], list[Job]], dict[str, str]]:
    """Fetch many (source, token) boards concurrently. Returns (results, errors)."""
    sem = asyncio.Semaphore(concurrency)
    results: dict[tuple[str, str], list[Job]] = {}
    errors: dict[str, str] = {}

    async with client() as c:
        async def one(source: str, token: str) -> None:
            async with sem:
                try:
                    results[(source, token)] = await BOARD_FETCHERS[source](c, token)
                except Exception as e:  # noqa: BLE001 - report per-board failures
                    errors[f"{source}:{token}"] = f"{type(e).__name__}: {e}"[:200]

        await asyncio.gather(*(one(s, t) for s, t in boards))
    return results, errors


def slug_candidates(company: str) -> list[str]:
    base = re.sub(r"[^a-z0-9 ]", "", company.lower()).strip()
    words = base.split()
    cands = {"".join(words), "-".join(words), words[0] if words else base}
    cands |= {c + suffix for c in list(cands) for suffix in ("hq", "inc")}
    return [c for c in cands if c]


async def find_boards(company: str) -> list[dict[str, Any]]:
    """Probe Greenhouse/Lever/Ashby for a company's public board."""
    found: list[dict[str, Any]] = []
    async with client() as c:
        async def probe(source: str, token: str) -> None:
            try:
                jobs = await BOARD_FETCHERS[source](c, token)
            except Exception:  # noqa: BLE001 - 404 means "not this slug"
                return
            # Lever returns [] for unknown slugs; Greenhouse/Ashby 404. Keep any 200.
            if jobs or source != "lever":
                found.append({"source": source, "token": token, "open_jobs": len(jobs)})

        await asyncio.gather(*(probe(s, t) for s in BOARD_FETCHERS for t in slug_candidates(company)))
    return sorted(found, key=lambda f: -f["open_jobs"])
