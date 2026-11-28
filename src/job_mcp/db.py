"""SQLite persistence: profile, watched companies, jobs, applications."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .text import extract_skills

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS companies (
    source TEXT NOT NULL,
    token TEXT NOT NULL,
    name TEXT,
    PRIMARY KEY (source, token)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT,
    remote INTEGER NOT NULL DEFAULT 0,
    url TEXT,
    apply_url TEXT,
    description TEXT,
    posted_at TEXT,
    fetched_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    skills TEXT  -- JSON list, extracted once at ingest
);
CREATE TABLE IF NOT EXISTS applications (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    status TEXT NOT NULL,
    cover_letter TEXT,
    answers TEXT,
    notes TEXT,
    resume_path TEXT,  -- the resume file actually attached
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

APPLICATION_STATUSES = (
    "drafted",      # packet prepared, not yet opened in browser
    "filled",       # form filled in browser, awaiting human submit
    "submitted",    # submitted (by tool or confirmed by user)
    "skipped",      # user decided not to apply
    "interviewing",
    "rejected",
    "offer",
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def data_dir() -> Path:
    d = Path(os.environ.get("JOB_MCP_HOME", Path.home() / ".job-mcp"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "jobs.db"


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(applications)")}
    if "resume_path" not in cols:
        conn.execute("ALTER TABLE applications ADD COLUMN resume_path TEXT")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- profile

def get_profile() -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT data FROM profile WHERE id = 1").fetchone()
    return json.loads(row["data"]) if row else None


def save_profile(profile: dict[str, Any]) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO profile (id, data) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
            (json.dumps(profile),),
        )


# -------------------------------------------------------------- companies

def _norm_token(source: str, token: str) -> str:
    # Workday site names are case-sensitive (".../External_Career_Site"); slugs aren't.
    return token.strip() if source == "workday" else token.strip().lower()


def add_companies(source: str, tokens: list[str]) -> None:
    with connect() as c:
        c.executemany(
            "INSERT OR IGNORE INTO companies (source, token) VALUES (?, ?)",
            [(source, _norm_token(source, t)) for t in tokens if t.strip()],
        )


def remove_companies(source: str, tokens: list[str]) -> int:
    """Stop watching boards and drop their jobs from rankings. Applications are kept;
    re-adding the board and running discover_jobs brings live postings back."""
    toks = [_norm_token(source, t) for t in tokens]
    with connect() as c:
        cur = c.executemany("DELETE FROM companies WHERE source = ? AND token = ?",
                            [(source, t) for t in toks])
        removed = cur.rowcount
        # Jobs store the board's company: the slug, or the tenant for Workday.
        companies = [t.split("/")[0] if source == "workday" else t for t in toks]
        c.executemany("UPDATE jobs SET active = 0 WHERE source = ? AND company = ?",
                      [(source, co) for co in companies])
        return removed


def list_companies() -> list[dict[str, str]]:
    with connect() as c:
        rows = c.execute("SELECT source, token FROM companies ORDER BY source, token").fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------- jobs

JOB_FIELDS = ("id", "source", "company", "title", "location", "remote", "url",
              "apply_url", "description", "posted_at")


def upsert_jobs(jobs: list[dict[str, Any]]) -> int:
    ts = now()
    with connect() as c:
        c.executemany(
            """INSERT INTO jobs (id, source, company, title, location, remote, url,
                                 apply_url, description, posted_at, fetched_at, skills, active)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
               ON CONFLICT(id) DO UPDATE SET
                 title = excluded.title, location = excluded.location,
                 remote = excluded.remote, url = excluded.url,
                 apply_url = excluded.apply_url, description = excluded.description,
                 posted_at = excluded.posted_at, fetched_at = excluded.fetched_at,
                 skills = excluded.skills, active = 1""",
            [tuple(int(j[f]) if f == "remote" else j.get(f) for f in JOB_FIELDS)
             + (ts, json.dumps(extract_skills(f"{j['title']}\n{j.get('description') or ''}")))
             for j in jobs],
        )
    return len(jobs)


def mark_inactive(source: str, company: str, live_ids: set[str]) -> None:
    """Jobs from a board we just refreshed that weren't returned have been closed."""
    with connect() as c:
        rows = c.execute(
            "SELECT id FROM jobs WHERE source = ? AND company = ? AND active = 1",
            (source, company),
        ).fetchall()
        stale = [(r["id"],) for r in rows if r["id"] not in live_ids]
        c.executemany("UPDATE jobs SET active = 0 WHERE id = ?", stale)


def board_jobs(source: str, company: str) -> dict[str, dict[str, Any]]:
    """Stored jobs for one board, by id (lets fetchers skip re-downloading details)."""
    with connect() as c:
        rows = c.execute("SELECT * FROM jobs WHERE source = ? AND company = ?",
                         (source, company)).fetchall()
    return {r["id"]: _job_row(r) for r in rows}


def _job_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["skills"] = json.loads(d["skills"]) if d.get("skills") else None
    return d


def get_job(job_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return _job_row(row) if row else None


def active_jobs() -> list[dict[str, Any]]:
    with connect() as c:
        rows = c.execute(
            """SELECT j.*, a.status AS application_status FROM jobs j
               LEFT JOIN applications a ON a.job_id = j.id
               WHERE j.active = 1"""
        ).fetchall()
    return [_job_row(r) for r in rows]


# ----------------------------------------------------------- applications

def upsert_application(job_id: str, status: str, cover_letter: str | None = None,
                       answers: dict | None = None, notes: str | None = None,
                       resume_path: str | None = None) -> None:
    if status not in APPLICATION_STATUSES:
        raise ValueError(f"status must be one of {APPLICATION_STATUSES}")
    ts = now()
    with connect() as c:
        c.execute(
            """INSERT INTO applications (job_id, status, cover_letter, answers, notes,
                                         resume_path, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(job_id) DO UPDATE SET
                 status = excluded.status,
                 cover_letter = COALESCE(excluded.cover_letter, applications.cover_letter),
                 answers = COALESCE(excluded.answers, applications.answers),
                 notes = COALESCE(excluded.notes, applications.notes),
                 resume_path = COALESCE(excluded.resume_path, applications.resume_path),
                 updated_at = excluded.updated_at""",
            (job_id, status, cover_letter, json.dumps(answers) if answers else None,
             notes, resume_path, ts, ts),
        )


def get_application(job_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["answers"] = json.loads(d["answers"]) if d["answers"] else {}
    return d


def list_applications(status: str | None = None) -> list[dict[str, Any]]:
    q = """SELECT a.job_id, a.status, a.notes, a.resume_path, a.created_at, a.updated_at,
                  j.company, j.title, j.url
           FROM applications a JOIN jobs j ON j.id = a.job_id"""
    args: tuple = ()
    if status:
        q += " WHERE a.status = ?"
        args = (status,)
    q += " ORDER BY a.updated_at DESC"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]
