"""Job sources. All use public, unauthenticated job-board APIs.

Each fetcher returns normalized job dicts with keys matching db.JOB_FIELDS.
Applying is supported (via browser form filling) for greenhouse, lever and
ashby. Remotive jobs link out to arbitrary sites and are apply-manually.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import re
import time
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


# Workday career sites: https://{tenant}.{wdN}.myworkdayjobs.com/[{locale}/]{site}
# Stored as the token "tenant/wdN/site". The public "cxs" JSON API lists and
# searches postings; each posting's description needs one more request.
WORKDAY_URL_RE = re.compile(
    r"(?:https?://)?(?P<tenant>[\w-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com/"
    r"(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[\w-]+)", re.I)
WORKDAY_TOKEN_RE = re.compile(r"^[\w-]+/wd\d+/[\w-]+$", re.I)
WORKDAY_PAGE = 20              # the API's maximum page size
WORKDAY_PAGES_PER_QUERY = 2    # top 40 postings per search...
WORKDAY_MAX_REQUESTS = 8       # ...but at most this many listing requests per board (~2 min)
# Workday allows roughly 5 requests a minute per IP, then answers 429 for about a
# minute. Stay under it: at most 4 requests per host in any 60 seconds.
WORKDAY_RATE = (4, 60.0)
_workday_calls: dict[str, collections.deque] = {}


def workday_token(s: str) -> str:
    """Normalize a Workday career-site URL (or an existing token) to tenant/wdN/site."""
    s = s.strip()
    if WORKDAY_TOKEN_RE.match(s):
        return s
    m = WORKDAY_URL_RE.search(s)
    if not m:
        raise ValueError(f"Not a Workday career-site URL: {s!r} "
                         "(expected https://<company>.wd<N>.myworkdayjobs.com/<site>)")
    return f"{m['tenant'].lower()}/{m['wd'].lower()}/{m['site']}"


def _workday_urls(token: str) -> tuple[str, str, str, str]:
    tenant, wd, site = token.split("/")
    host = f"https://{tenant}.{wd}.myworkdayjobs.com"
    return tenant, site, host, f"{host}/wday/cxs/{tenant}/{site}"


async def _throttle(host: str) -> None:
    limit, window = WORKDAY_RATE
    calls = _workday_calls.setdefault(host, collections.deque())
    while True:
        now = time.monotonic()
        while calls and now - calls[0] >= window:
            calls.popleft()
        if len(calls) < limit:
            calls.append(now)
            return
        await asyncio.sleep(window - (now - calls[0]) + 0.5)


async def _polite(client: httpx.AsyncClient, method: str, url: str, **kw: Any) -> httpx.Response:
    """Rate-limited request with backoff on 429/503, honoring Retry-After."""
    host = httpx.URL(url).host
    for attempt in range(4):
        await _throttle(host)
        r = await client.request(method, url, **kw)
        if r.status_code not in (429, 503) or attempt == 3:
            break
        retry_after = r.headers.get("retry-after", "")
        wait = float(retry_after) if retry_after.isdigit() else 20 * 2 ** attempt
        log.info("%s %s -> %s; retrying in %ss", method, url, r.status_code, wait)
        await asyncio.sleep(min(wait, 90))
    r.raise_for_status()
    if r.history or "json" not in r.headers.get("content-type", ""):
        # Workday sends whole server clusters to a maintenance page (often weekends).
        raise RuntimeError(f"Workday site unavailable (ended at {r.url}); try again later")
    return r


def workday_job_id(tenant: str, path: str) -> str:
    # The path's last segment ("Software-Engineer_JR123") is stable and known from the
    # listing, so stored postings are recognised without another request.
    return f"workday:{tenant}:{path.rstrip('/').rsplit('/', 1)[-1]}"


async def fetch_workday(client: httpx.AsyncClient, token: str, queries: list[str] | None = None,
                        known: dict[str, Job] | None = None) -> list[Job]:
    """Search a Workday site (by `queries`, else everything) from its listing pages.
    Descriptions aren't in the listing; fetch_workday_detail adds one on demand.
    Descriptions already stored in `known` are kept."""
    tenant, site, host, api = _workday_urls(token)
    known = known or {}
    found: dict[str, dict] = {}
    queries = list(dict.fromkeys(q.strip() for q in queries or [] if q.strip())) or [""]
    # Every desired title gets searched; with many titles, fewer pages each.
    pages = max(1, min(WORKDAY_PAGES_PER_QUERY, WORKDAY_MAX_REQUESTS // len(queries)))
    for q in queries:
        for page in range(pages):
            r = await _polite(client, "POST", f"{api}/jobs", json={
                "appliedFacets": {}, "limit": WORKDAY_PAGE, "offset": page * WORKDAY_PAGE,
                "searchText": q})
            data = r.json()
            posts = data.get("jobPostings") or []
            for p in posts:
                if p.get("externalPath"):
                    found.setdefault(p["externalPath"], p)
            if len(posts) < WORKDAY_PAGE or (page == 0 and (data.get("total") or 0) <= WORKDAY_PAGE):
                break

    out: list[Job] = []
    for path, p in found.items():
        jid = workday_job_id(tenant, path)
        old = known.get(jid) or {}
        if old.get("description"):
            out.append(old)  # keep the details fetched earlier
            continue
        loc = p.get("locationsText") or ""
        url = f"{host}/{site}{path}"
        out.append({
            "id": jid, "source": "workday", "company": tenant, "title": p.get("title", ""),
            "location": loc, "remote": _is_remote(loc), "url": url, "apply_url": f"{url}/apply",
            "description": None, "posted_at": p.get("postedOn"),
        })
    return out


async def fetch_workday_detail(client: httpx.AsyncClient, job: Job) -> Job:
    """Fill in a Workday posting's description, full location list and remote type."""
    m = WORKDAY_URL_RE.search(job["url"])
    if not m:
        raise ValueError(f"Not a Workday job URL: {job['url']}")
    tenant, site = m["tenant"].lower(), m["site"]
    path = job["url"].split(f"/{site}", 1)[1]
    host = f"https://{m['tenant']}.{m['wd']}.myworkdayjobs.com"
    info = (await _polite(client, "GET", f"{host}/wday/cxs/{tenant}/{site}{path}")).json()
    info = info.get("jobPostingInfo") or {}
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    loc = "; ".join(l for l in locs if l) or job.get("location")
    url = info.get("externalUrl") or job["url"]
    return {**job, "title": info.get("title") or job["title"], "location": loc,
            "remote": "remote" in (info.get("remoteType") or "").lower() or _is_remote(loc),
            "url": url, "apply_url": f"{url}/apply",
            "description": strip_html(info.get("jobDescription")),
            "posted_at": info.get("startDate") or job.get("posted_at")}


BOARD_FETCHERS: dict[str, Callable[[httpx.AsyncClient, str], Awaitable[list[Job]]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "workday": fetch_workday,
}
# Forms open_application can fill. Workday needs a per-company account and a
# multi-page wizard, so it's opened for the user to complete (ASSISTED_SOURCES).
APPLYABLE_SOURCES = {"greenhouse", "lever", "ashby"}
ASSISTED_SOURCES = {"workday"}


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True)


async def fetch_boards(boards: list[tuple[str, str]], concurrency: int = 8,
                       workday_queries: list[str] | None = None,
                       workday_known: dict[str, dict[str, Job]] | None = None,
                       on_board: Callable[[str, str, list[Job]], Awaitable[None]] | None = None
                       ) -> tuple[dict[tuple[str, str], list[Job]], dict[str, str]]:
    """Fetch many (source, token) boards concurrently. Returns (results, errors).
    Workday boards are searched with `workday_queries` (big employers list thousands);
    `workday_known` maps token -> already-stored postings so they aren't re-fetched.
    `on_board(source, token, jobs)` runs as each board finishes, so results are saved
    even if a slow board never completes."""
    sem = asyncio.Semaphore(concurrency)
    results: dict[tuple[str, str], list[Job]] = {}
    errors: dict[str, str] = {}

    async with client() as c:
        async def one(source: str, token: str) -> None:
            async with sem:
                try:
                    if source == "workday":
                        results[(source, token)] = await fetch_workday(
                            c, token, workday_queries, (workday_known or {}).get(token))
                    else:
                        results[(source, token)] = await BOARD_FETCHERS[source](c, token)
                    if on_board:
                        await on_board(source, token, results[(source, token)])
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

        await asyncio.gather(*(probe(s, t) for s in APPLYABLE_SOURCES for t in slug_candidates(company)))
    return sorted(found, key=lambda f: -f["open_jobs"])
