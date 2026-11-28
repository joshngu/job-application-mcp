"""MCP server entry point: resume -> discover -> rank -> tailor -> apply -> track."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from mcp.server.mcpserver import MCPServer

from . import apply as applier
from . import db, matching, sources
from .resume import extract_text, parse_resume

logging.basicConfig(stream=sys.stderr, level=logging.INFO)  # stdout is the MCP channel
logging.getLogger("httpx").setLevel(logging.WARNING)

Source = Literal["greenhouse", "lever", "ashby"]
DONE_STATUSES = {"submitted", "skipped", "interviewing", "rejected", "offer"}


@asynccontextmanager
async def lifespan(_: MCPServer) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await applier.shutdown()


mcp = MCPServer(
    "job-application",
    instructions=(
        "End-to-end job applications. Typical flow: load_resume -> update_profile (confirm "
        "preferences with the user) -> find_company_boards/add_companies -> discover_jobs -> "
        "rank_jobs -> get_job (read it, write a tailored cover letter) -> open_application -> "
        "fill_application. Never pass submit=true without the user explicitly approving that "
        "specific application. Never invent facts about the candidate in answers or cover letters; "
        "ask the user when a required question can't be answered from the profile."
    ),
    lifespan=lifespan,
)


def _require_profile() -> dict[str, Any]:
    p = db.get_profile()
    if not p:
        raise ValueError("No profile yet. Call load_resume first.")
    return p


def _require_job(job_id: str) -> dict[str, Any]:
    j = db.get_job(job_id)
    if not j:
        raise ValueError(f"Unknown job_id {job_id!r}. Use rank_jobs to get valid ids.")
    return j


# ----------------------------------------------------------------- profile

@mcp.tool()
def load_resume(path: str) -> dict[str, Any]:
    """Load a resume (.pdf, .docx, .txt, .md), parse it into a profile and store it.

    Returns the parsed profile plus the raw text so you can correct mistakes with
    update_profile. Replaces any existing profile but keeps stated preferences.
    """
    src = Path(path).expanduser().resolve()
    text = extract_text(src)
    if len(text.strip()) < 100:
        raise ValueError("Extracted almost no text — is the PDF a scanned image? Try a .docx or .txt.")
    stored = db.data_dir() / f"resume{src.suffix.lower()}"
    shutil.copyfile(src, stored)

    parsed = parse_resume(text)
    old = db.get_profile() or {}
    for keep in ("desired_titles", "desired_locations", "remote_ok", "exclude_keywords",
                 "work_authorization", "requires_sponsorship", "location", "website",
                 "current_company"):
        if old.get(keep):
            parsed[keep] = old[keep]
    parsed.update(resume_path=str(stored), resume_text=text)
    db.save_profile(parsed)
    return {"profile": {k: v for k, v in parsed.items() if k != "resume_text"},
            "resume_text": text[:6000]}


@mcp.tool()
def get_profile() -> dict[str, Any]:
    """Return the stored candidate profile (without full resume text)."""
    p = _require_profile()
    return {k: v for k, v in p.items() if k != "resume_text"}


@mcp.tool()
def update_profile(updates: dict[str, Any]) -> dict[str, Any]:
    """Merge fields into the profile.

    Common keys: name, first_name, last_name, email, phone, linkedin, github, website,
    location, current_company, skills (list), desired_titles (list),
    desired_locations (list, e.g. ["new york", "san francisco"]), remote_ok (bool),
    exclude_keywords (list; drops jobs whose title/company contains them),
    years_experience (number), work_authorization (str), requires_sponsorship (bool).
    """
    p = _require_profile()
    for k, v in updates.items():
        if k in ("resume_text", "resume_path"):
            continue
        p[k] = v
    db.save_profile(p)
    return {k: v for k, v in p.items() if k != "resume_text"}


# ---------------------------------------------------------------- sources

@mcp.tool()
async def find_company_boards(companies: list[str]) -> dict[str, Any]:
    """Probe Greenhouse, Lever and Ashby for each company's public job board.

    Returns candidate (source, token) pairs with open job counts. Pass the good
    ones to add_companies.
    """
    results = await asyncio.gather(*(sources.find_boards(c) for c in companies))
    return {c: r or "no public Greenhouse/Lever/Ashby board found" for c, r in zip(companies, results)}


@mcp.tool()
def add_companies(source: Source, tokens: list[str]) -> list[dict[str, str]]:
    """Add company boards to the watchlist. token = board slug, e.g. greenhouse 'stripe'
    (boards.greenhouse.io/stripe), lever 'palantir' (jobs.lever.co/palantir),
    ashby 'ramp' (jobs.ashbyhq.com/ramp)."""
    db.add_companies(source, tokens)
    return db.list_companies()


@mcp.tool()
def remove_companies(source: Source, tokens: list[str]) -> list[dict[str, str]]:
    """Remove company boards from the watchlist."""
    db.remove_companies(source, tokens)
    return db.list_companies()


@mcp.tool()
def list_companies() -> list[dict[str, str]]:
    """List watched company boards."""
    return db.list_companies()


@mcp.tool()
async def discover_jobs(include_remotive: bool = True,
                        remotive_queries: list[str] | None = None) -> dict[str, Any]:
    """Fetch current postings from every watched board (and optionally Remotive's
    remote-jobs feed, searched by your desired titles). Stores them locally and
    marks closed postings inactive. Run before rank_jobs."""
    boards = [(c["source"], c["token"]) for c in db.list_companies()]
    results, errors = await sources.fetch_boards(boards)
    total = 0
    for (source, token), jobs in results.items():
        # skill extraction in upsert is CPU-bound; keep the event loop responsive
        total += await asyncio.to_thread(db.upsert_jobs, jobs)
        db.mark_inactive(source, token, {j["id"] for j in jobs})

    remotive = 0
    if include_remotive:
        profile = db.get_profile() or {}
        queries = remotive_queries or (profile.get("desired_titles") or [])[:3]
        async with sources.client() as c:
            for q in queries:
                try:
                    jobs = await sources.fetch_remotive(c, q)
                    remotive += await asyncio.to_thread(db.upsert_jobs, jobs)
                except Exception as e:  # noqa: BLE001
                    errors[f"remotive:{q}"] = str(e)[:200]

    if not boards and not remotive:
        return {"jobs_fetched": 0, "hint": "Watchlist is empty. Use find_company_boards + add_companies."}
    return {"boards_fetched": len(results), "board_jobs": total, "remotive_jobs": remotive,
            "errors": errors}


# ---------------------------------------------------------------- ranking

@mcp.tool()
def rank_jobs(limit: int = 20, min_score: float = 0, remote_only: bool = False,
              location_strict: bool = False, include_applied: bool = False,
              applyable_only: bool = False) -> list[dict[str, Any]]:
    """Rank stored jobs against the profile (0-100) with an explanation per job.

    location_strict drops jobs that don't match desired_locations (unless remote and
    remote_ok). applyable_only keeps only Greenhouse/Lever/Ashby jobs that
    open_application can fill.
    """
    profile = _require_profile()
    jobs = db.active_jobs()
    if not include_applied:
        jobs = [j for j in jobs if j.get("application_status") not in DONE_STATUSES]
    if applyable_only:
        jobs = [j for j in jobs if j["source"] in sources.APPLYABLE_SOURCES]
    ranked = matching.rank(jobs, profile, remote_only=remote_only, location_strict=location_strict)
    return [r for r in ranked if r["score"] >= min_score][:limit]


@mcp.tool()
def get_job(job_id: str, max_chars: int = 8000) -> dict[str, Any]:
    """Full job posting plus match analysis. Read this before writing a cover letter."""
    job = _require_job(job_id)
    profile = _require_profile()
    match = matching.rank([job], profile)
    job["description"] = (job.get("description") or "")[:max_chars]
    job["match"] = match[0] if match else None
    job["applyable"] = job["source"] in sources.APPLYABLE_SOURCES
    job["application"] = db.get_application(job_id)
    return job


# ------------------------------------------------------------------ apply

@mcp.tool()
async def open_application(job_id: str) -> dict[str, Any]:
    """Open the job's application form in a visible browser and list its fields.

    'auto_filled' fields will be filled from the profile. 'needs_answers' are the
    rest (custom questions, EEO, work authorization...). Draft answers for them —
    using only facts from the profile or the user — and pass them to
    fill_application keyed by field label (or key).
    """
    job = _require_job(job_id)
    if job["source"] not in sources.APPLYABLE_SOURCES:
        return {"applyable": False, "apply_url": job["apply_url"],
                "next": "This source links to an external site; apply manually and then "
                        "call update_application(status='submitted')."}
    result = await applier.open_form(job, _require_profile())
    if not (db.get_application(job_id) or {}).get("status"):
        db.upsert_application(job_id, "drafted")
    return result


@mcp.tool()
async def fill_application(job_id: str, answers: dict[str, Any] | None = None,
                           cover_letter: str | None = None, submit: bool = False) -> dict[str, Any]:
    """Fill the open application form: profile fields, resume upload, cover letter
    (uploaded as .docx or pasted into a text box), and your `answers`
    ({label_or_key: value}; for radio/select give the option text).

    submit=false (default) leaves the filled form open for the human to review and
    submit. Only set submit=true after the user explicitly approves this application.
    Returns filled/failed/unanswered fields and a screenshot path.
    """
    job = _require_job(job_id)
    if job["source"] not in sources.APPLYABLE_SOURCES:
        raise ValueError("Not an applyable source; apply manually at " + str(job["apply_url"]))
    answers = answers or {}
    result = await applier.fill_form(job, _require_profile(), answers, cover_letter, submit)
    status = "submitted" if result["submitted"] else "filled"
    db.upsert_application(job_id, status, cover_letter=cover_letter, answers=answers)
    result["status"] = status
    return result


@mcp.tool()
async def close_application(job_id: str) -> dict[str, Any]:
    """Close the browser tab for a job's application."""
    return {"closed": await applier.close_form(job_id)}


# --------------------------------------------------------------- tracking

@mcp.tool()
def update_application(job_id: str, status: Literal[
        "drafted", "filled", "submitted", "skipped", "interviewing", "rejected", "offer"],
        notes: str | None = None) -> dict[str, Any] | None:
    """Set an application's status (e.g. 'submitted' after the user clicks submit,
    'skipped' to hide a job from rankings)."""
    _require_job(job_id)
    db.upsert_application(job_id, status, notes=notes)
    return db.get_application(job_id)


@mcp.tool()
def list_applications(status: str | None = None) -> list[dict[str, Any]]:
    """List tracked applications, optionally filtered by status."""
    return db.list_applications(status)


# ---------------------------------------------------------------- prompts

@mcp.prompt()
def apply_to_best_jobs(resume_path: str, how_many: int = 5) -> str:
    """Guided end-to-end workflow: resume in, applications out."""
    return f"""Help me apply to the {how_many} most relevant jobs for my resume at {resume_path}.

1. load_resume("{resume_path}"). Show me the parsed profile, fix obvious parse errors with
   update_profile, then ask me to confirm: target titles, locations / remote, seniority,
   work authorization & sponsorship, anything to exclude.
2. Ask which companies I'm interested in (or suggest 15-30 that fit my background). Use
   find_company_boards then add_companies for the ones that have boards.
3. discover_jobs, then rank_jobs(limit=25, applyable_only=true). Present the top matches as a
   table (score, title, company, location, key matched/missing skills) and recommend
   {how_many}. Let me adjust the list.
4. For each approved job: get_job, write a concise tailored cover letter (no invented facts),
   open_application, draft answers for needs_answers fields (ask me for anything you can't
   answer truthfully from my profile), then fill_application with submit=false.
5. Tell me to review the browser window. Only submit (fill_application submit=true, or I press
   the button and you call update_application status='submitted') once I approve each one.
6. Finish with list_applications as a summary.
"""


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
