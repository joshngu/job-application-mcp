"""MCP server entry point: resume -> discover -> rank -> tailor -> apply -> track."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from mcp.server.mcpserver import MCPServer

from . import apply as applier
from . import db, matching, sources
from .resume import extract_text, parse_resume

logging.basicConfig(stream=sys.stderr, level=logging.INFO)  # stdout is the MCP channel
logging.getLogger("httpx").setLevel(logging.WARNING)

Source = Literal["greenhouse", "lever", "ashby", "workday"]
DONE_STATUSES = {"submitted", "assessment", "skipped", "interviewing", "rejected", "offer"}
Status = Literal["drafted", "filled", "submitted", "assessment", "interviewing", "rejected",
                 "offer", "skipped"]
FOLLOW_UP_DAYS = 14  # submitted with no news for this long: worth a follow-up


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
        "ask the user when a required question can't be answered from the profile. "
        "Tracking: record applications made anywhere with log_application, and keep statuses "
        "current from the user's email with the sync_applications_from_email prompt. Email is "
        "read-only: never send, draft, reply to, label, archive or delete messages."
    ),
    lifespan=lifespan,
)


def _require_profile() -> dict[str, Any]:
    p = db.get_profile()
    if not p:
        raise ValueError("No profile yet. Call load_resume first.")
    return p


RESUME_SUFFIXES = {".pdf", ".docx", ".doc", ".txt", ".md"}


def _profile_with_resume(resume_path: str | None) -> dict[str, Any]:
    """The profile, with resume_path swapped for a specific version if given."""
    profile = _require_profile()
    if resume_path:
        p = Path(resume_path).expanduser().resolve()
        if not p.is_file() or p.suffix.lower() not in RESUME_SUFFIXES:
            raise ValueError(f"Not a resume file: {p}")
        profile = {**profile, "resume_path": str(p)}
    return profile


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
    # Keep stated preferences across resume versions, but never carry one
    # person's answers (work authorization, location) onto someone else's resume.
    old_email, new_email = (old.get("email") or "").lower(), (parsed.get("email") or "").lower()
    if not (old_email and new_email and old_email != new_email):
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
def find_resumes(folder: str | None = None, limit: int = 40) -> list[dict[str, Any]]:
    """List resume versions on disk (PDF/DOCX/TXT/MD with resume, résumé or CV in the
    name), newest first. Searches `folder`, or Downloads, Documents and Desktop.
    Browser re-downloads ("Resume (3).pdf", "Copy of Resume.pdf") are collapsed into
    their newest file, with `copies` counting the rest. Names usually say what a
    version was tailored for (e.g. "Palantir_FDE_..."). Pick the best fit and pass it
    to fill_application(resume_path=...)."""
    roots = [Path(folder).expanduser()] if folder else \
        [Path.home() / d for d in ("Downloads", "Documents", "Desktop")]
    name_re = re.compile(r"resume|résumé|\bcv\b|_cv|cv_", re.I)
    found = {}
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if len(p.relative_to(root).parts) > 3:
                continue
            if p.suffix.lower() in RESUME_SUFFIXES and name_re.search(p.stem) and p.is_file():
                found[p.resolve()] = p.stat().st_mtime
    versions: dict[str, list[tuple[Path, float]]] = {}
    for p, t in found.items():
        versions.setdefault(_version_key(p), []).append((p, t))
    groups = sorted((sorted(v, key=lambda pt: -pt[1]) for v in versions.values()), key=lambda v: -v[0][1])
    return [{"path": str(v[0][0]), "name": v[0][0].name, "copies": len(v) - 1,
             "modified": datetime.fromtimestamp(v[0][1]).strftime("%Y-%m-%d %H:%M")}
            for v in groups[:limit]]


def _version_key(p: Path) -> str:
    """'Copy of Resume (2) (1).pdf' and 'Resume.pdf' are the same version."""
    stem = re.sub(r"^(copy of\s+)+", "", p.stem, flags=re.I)
    stem = re.sub(r"(\s*\(\d+\))+$", "", stem)
    return f"{p.parent}/{stem.strip().lower()}{p.suffix.lower()}"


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
    return {c: r or ("no public Greenhouse/Lever/Ashby board found. If the company uses Workday, "
                     "ask the user for (or look up) its <company>.wd<N>.myworkdayjobs.com URL and "
                     "pass it to add_companies(source='workday', ...)")
            for c, r in zip(companies, results)}


@mcp.tool()
def add_companies(source: Source, tokens: list[str]) -> list[dict[str, str]]:
    """Add company boards to the watchlist. token = board slug, e.g. greenhouse 'stripe'
    (boards.greenhouse.io/stripe), lever 'palantir' (jobs.lever.co/palantir),
    ashby 'ramp' (jobs.ashbyhq.com/ramp). For workday, pass the career-site URL,
    e.g. 'https://salesforce.wd12.myworkdayjobs.com/External_Career_Site'."""
    db.add_companies(source, _tokens(source, tokens))
    return db.list_companies()


def _tokens(source: str, tokens: list[str]) -> list[str]:
    return [sources.workday_token(t) for t in tokens] if source == "workday" else tokens


@mcp.tool()
def remove_companies(source: Source, tokens: list[str]) -> list[dict[str, str]]:
    """Remove company boards from the watchlist."""
    db.remove_companies(source, _tokens(source, tokens))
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
    marks closed postings inactive. Run before rank_jobs.

    Workday boards are searched by the first 3 desired titles (newest 40 each) and
    rate-limited to 4 requests a minute, so each Workday board adds 1-2 minutes."""
    boards = [(c["source"], c["token"]) for c in db.list_companies()]
    profile = db.get_profile() or {}
    # Workday boards are searched, not listed in full: big employers post thousands.
    workday_queries = (profile.get("desired_titles") or [])[:3] or None
    workday_known = {t: db.board_jobs("workday", t.split("/")[0]) for s, t in boards if s == "workday"}
    results, errors = await sources.fetch_boards(boards, workday_queries=workday_queries,
                                                 workday_known=workday_known)
    total = 0
    for (source, token), jobs in results.items():
        # skill extraction in upsert is CPU-bound; keep the event loop responsive
        total += await asyncio.to_thread(db.upsert_jobs, jobs)
        company = token.split("/")[0] if source == "workday" else token
        db.mark_inactive(source, company, {j["id"] for j in jobs})

    remotive = 0
    if include_remotive:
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
    remote_ok). applyable_only drops jobs open_application can't open (Remotive).
    Each result's apply_mode is 'auto' (form filled for you: Greenhouse/Lever/Ashby),
    'assisted' (Workday: opened for the user to complete) or 'manual' (external site).
    """
    profile = _require_profile()
    jobs = db.active_jobs()
    if not include_applied:
        jobs = [j for j in jobs if j.get("application_status") not in DONE_STATUSES]
    if applyable_only:
        jobs = [j for j in jobs if _apply_mode(j["source"]) != "manual"]
    ranked = matching.rank(jobs, profile, remote_only=remote_only, location_strict=location_strict)
    no_desc = {j["id"] for j in jobs if not j.get("description")}
    for r in ranked:
        r["apply_mode"] = _apply_mode(r["source"])
        if r["job_id"] in no_desc:
            # Scored on title and location only; get_job downloads the description.
            r["details_pending"] = True
    return [r for r in ranked if r["score"] >= min_score][:limit]


def _apply_mode(source: str) -> str:
    if source in sources.APPLYABLE_SOURCES:
        return "auto"
    return "assisted" if source in sources.ASSISTED_SOURCES else "manual"


@mcp.tool()
async def get_job(job_id: str, max_chars: int = 8000) -> dict[str, Any]:
    """Full job posting plus match analysis. Read this before writing a cover letter.
    For Workday postings this also downloads the description the first time."""
    job = _require_job(job_id)
    profile = _require_profile()
    if job["source"] == "workday" and not job.get("description"):
        async with sources.client() as c:
            job = {**job, **await sources.fetch_workday_detail(c, job)}
        await asyncio.to_thread(db.upsert_jobs, [job])
        job = {**_require_job(job_id), "application_status": job.get("application_status")}
    match = matching.rank([job], profile)
    job["description"] = (job.get("description") or "")[:max_chars]
    job["match"] = match[0] if match else None
    job["applyable"] = job["source"] in sources.APPLYABLE_SOURCES
    job["apply_mode"] = _apply_mode(job["source"])
    job["application"] = db.get_application(job_id)
    return job


# ------------------------------------------------------------------ apply

@mcp.tool()
async def open_application(job_id: str, resume_path: str | None = None) -> dict[str, Any]:
    """Open the job's application form in a visible browser and list its fields.

    'auto_filled' fields will be filled from the profile. 'needs_answers' are the
    rest (custom questions, EEO, work authorization...). Draft answers for them —
    using only facts from the profile or the user — and pass them to
    fill_application keyed by field label (or key). resume_path picks a specific
    resume version (see find_resumes); default is the one from load_resume.
    """
    job = _require_job(job_id)
    if job["source"] in sources.ASSISTED_SOURCES:
        url = await applier.open_assisted(job)
        if not (db.get_application(job_id) or {}).get("status"):
            db.upsert_application(job_id, "drafted",
                                  resume_path=_profile_with_resume(resume_path).get("resume_path"))
        return {
            "applyable": "assisted", "url": url,
            "resume_to_upload": _profile_with_resume(resume_path).get("resume_path"),
            "next": ("Workday application opened in the browser. Tell the user to create the "
                     "account or sign in, and verify their email if asked; they do this themselves "
                     "(never ask for or type their password, and don't read their email). Then call "
                     "wait_for_signin(job_id), repeating while it says it's still waiting. Once "
                     "signed in, the wizard is: My Information, My Experience, Application "
                     "Questions, Voluntary Disclosures, Review. Give the user answers to paste, "
                     "using only facts from the profile. When they submit, call "
                     "update_application(status='submitted')."),
        }
    if job["source"] not in sources.APPLYABLE_SOURCES:
        return {"applyable": False, "apply_url": job["apply_url"],
                "next": "This source links to an external site; apply manually and then "
                        "call update_application(status='submitted')."}
    result = await applier.open_form(job, _profile_with_resume(resume_path))
    if not (db.get_application(job_id) or {}).get("status"):
        db.upsert_application(job_id, "drafted")
    return result


@mcp.tool()
async def fill_application(job_id: str, answers: dict[str, Any] | None = None,
                           cover_letter: str | None = None, submit: bool = False,
                           resume_path: str | None = None) -> dict[str, Any]:
    """Fill the open application form: profile fields, resume upload, cover letter
    (uploaded as .docx or pasted into a text box), and your `answers`
    ({label_or_key: value}; for radio/select give the option text; true/false for Yes/No).
    resume_path attaches a specific resume version (see find_resumes).

    submit=false (default) leaves the filled form open for the human to review and
    submit. Only set submit=true after the user explicitly approves this application.
    Returns filled/failed/unanswered fields and a screenshot path.
    """
    job = _require_job(job_id)
    if job["source"] in sources.ASSISTED_SOURCES:
        raise ValueError("Workday forms aren't auto-filled yet. Use open_application, let the user "
                         "complete the wizard, then update_application(status='submitted').")
    if job["source"] not in sources.APPLYABLE_SOURCES:
        raise ValueError("Not an applyable source; apply manually at " + str(job["apply_url"]))
    answers = answers or {}
    profile = _profile_with_resume(resume_path)
    result = await applier.fill_form(job, profile, answers, cover_letter, submit)
    status = "submitted" if result["submitted"] else "filled"
    db.upsert_application(job_id, status, source="tool", cover_letter=cover_letter, answers=answers,
                          resume_path=profile.get("resume_path"))
    result["status"] = status
    result["resume_attached"] = profile.get("resume_path")
    return result


@mcp.tool()
async def wait_for_signin(job_id: str, timeout_seconds: int = 90) -> dict[str, Any]:
    """Wait while the user creates a Workday account, verifies their email and signs in
    in the open application window. Watches the window only: it never reads the user's
    email or password. Returns signed_in=true once the wizard is past sign-in, or
    signed_in=false with what it's waiting for after timeout_seconds (call it again)."""
    job = _require_job(job_id)
    if job["source"] not in sources.ASSISTED_SOURCES:
        raise ValueError("wait_for_signin is for Workday applications (apply_mode 'assisted').")
    return await applier.wait_for_signin(job_id, min(max(timeout_seconds, 5), 300))


@mcp.tool()
async def close_application(job_id: str) -> dict[str, Any]:
    """Close the browser tab for a job's application."""
    return {"closed": await applier.close_form(job_id)}


# --------------------------------------------------------------- tracking

@mcp.tool()
def update_application(job_id: str, status: Status, notes: str | None = None,
                       at: str | None = None, source: Literal["user", "email"] = "user",
                       evidence: str | None = None) -> dict[str, Any] | None:
    """Set an application's status (e.g. 'submitted' after the user clicks submit,
    'skipped' to hide a job from rankings).

    at: when it happened (ISO date or datetime; default now), e.g. an email's date.
    source='email' for changes read from the user's email: those never move a status
    backwards (rejections and offers always apply). evidence: what showed it, e.g.
    'gmail:<message id> | <subject>'; the same evidence is never recorded twice."""
    _require_job(job_id)
    result = db.upsert_application(job_id, status, notes=notes, at=at, source=source,
                                   evidence=evidence)
    return {**(db.get_application(job_id) or {}), "result": result}


@mcp.tool()
def log_application(company: str, title: str, status: Status = "submitted",
                    applied_on: str | None = None, url: str | None = None,
                    location: str | None = None, resume_path: str | None = None,
                    notes: str | None = None, source: Literal["user", "email"] = "user",
                    evidence: str | None = None) -> dict[str, Any]:
    """Record an application made anywhere: LinkedIn, a referral, a company site, a
    Workday form, or one found in the user's email. Reuses the stored job when company
    and title match (any source); otherwise stores it as a manual entry.

    applied_on: when (ISO date; default now). For email, pass the email's date,
    source='email' and evidence='gmail:<message id> | <subject>'."""
    job = db.find_job_by_name(company, title)
    job_id = job["id"] if job else db.add_manual_job(company, title, url, location)
    result = db.upsert_application(job_id, status, notes=notes, at=applied_on, source=source,
                                   evidence=evidence, resume_path=resume_path)
    return {"job_id": job_id, "matched_existing_job": bool(job), **result}


def _days_since(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).days


@mcp.tool()
def list_applications(status: str | None = None, company: str | None = None) -> list[dict[str, Any]]:
    """List tracked applications, newest activity first, optionally filtered by status
    or company. Each has applied_on, days_since_update, and follow_up=true when it's
    been 'submitted' with no news for 14+ days."""
    out = []
    for a in db.list_applications(status, company):
        days = _days_since(a["updated_at"])
        out.append({**a, "applied_on": (a["created_at"] or "")[:10], "days_since_update": days,
                    "follow_up": a["status"] == "submitted" and (days or 0) >= FOLLOW_UP_DAYS})
    return out


@mcp.tool()
def application_history(job_id: str) -> dict[str, Any]:
    """Every status change for one application, oldest first, with its date, source and
    evidence (events marked applied=false were ignored as backwards moves)."""
    _require_job(job_id)
    return {"application": db.get_application(job_id), "events": db.application_events(job_id)}


@mcp.tool()
def application_summary() -> dict[str, Any]:
    """Pipeline overview: counts by status, how many applications got any response,
    and the ones due a follow-up."""
    apps = list_applications()
    counts: dict[str, int] = {}
    for a in apps:
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    applied = [a for a in apps if a["status"] in ("submitted", "assessment", "interviewing",
                                                   "rejected", "offer")]
    heard_back = [a for a in applied if a["status"] != "submitted"]
    return {
        "by_status": counts,
        "applied": len(applied),
        "heard_back": len(heard_back),
        "response_rate": round(len(heard_back) / len(applied), 2) if applied else None,
        "follow_ups": [{"job_id": a["job_id"], "company": a["company"], "title": a["title"],
                        "days_since_update": a["days_since_update"]} for a in apps if a["follow_up"]],
    }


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
   table (score, title, company, location, apply mode, key matched/missing skills) and recommend
   {how_many}. Let me adjust the list.
4. For each approved job: get_job, write a concise tailored cover letter (no invented facts),
   pick the best-fitting resume version from find_resumes (tell me which one and why),
   open_application, draft answers for needs_answers fields (ask me for anything you can't
   answer truthfully from my profile), then fill_application with submit=false.
   For apply_mode 'assisted' (Workday): open_application, then I create the account, verify my
   email and sign in myself while you call wait_for_signin; then give me your drafted answers
   for each wizard page to paste in.
5. Tell me to review the browser window. Only submit (fill_application submit=true, or I press
   the button and you call update_application status='submitted') once I approve each one.
6. Finish with list_applications as a summary.
"""


@mcp.prompt()
def sync_applications_from_email(since: str = "2026/08/01") -> str:
    """Keep the application tracker current from the user's email (read-only)."""
    return f"""Update my job-application tracker from my email since {since}.

Rules: you may only READ email. Never send, draft, reply to, forward, label, archive,
mark, or delete anything. Record only the company, the role, the status, the email's
date, and "gmail:<message id> | <subject>" as evidence; don't copy message bodies.

1. Search my mail after:{since} with queries like these (one at a time, all pages):
   - "thank you for applying" OR "thanks for applying" OR "application received" OR
     "we received your application" OR "your application to" OR "application submitted"
   - "online assessment" OR "coding challenge" OR HackerRank OR CodeSignal OR "technical assessment"
   - interview (schedule OR invitation OR "next steps") OR "phone screen" OR "recruiter call"
   - "unfortunately" OR "not moving forward" OR "other candidates" OR "decided not to proceed"
     OR "position has been filled"
   - "offer letter" OR "pleased to offer" OR "offer of employment"
2. For each message about MY application, work out the company, the role title (as written
   in the email; use "Unknown role" if it isn't named) and the status:
   submitted (confirmation) | assessment | interviewing | rejected | offer.
   Skip job alerts, newsletters, marketing, cold recruiter outreach, "finish your
   application" reminders, and anything you're unsure is about an application I made.
3. Call list_applications(company=...) to find an existing application. If one matches
   (same company, same or clearly the same role), call update_application(job_id, status,
   at=<email date>, source="email", evidence=...). Otherwise call log_application(company,
   title, status, applied_on=<email date>, source="email", evidence=...). A rejection or
   assessment for a role with no confirmation email still gets logged.
4. Finish with application_summary and a short list of what changed, plus anything you
   skipped because you weren't sure.
"""


@mcp.tool()
def email_sync_instructions(since: str | None = None) -> str:
    """Step-by-step instructions for updating the application tracker from the user's
    email (read-only). Call this, then follow the instructions: it's how a scheduled
    daily sync or a back-fill runs, since a model can't start an MCP prompt itself.
    since: YYYY/MM/DD to search from; default 2 days ago."""
    since = since or (date.today() - timedelta(days=2)).strftime("%Y/%m/%d")
    return sync_applications_from_email(since)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
