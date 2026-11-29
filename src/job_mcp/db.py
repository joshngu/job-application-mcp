"""SQLite persistence: profile, watched companies, jobs, applications."""

from __future__ import annotations

import json
import os
import re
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
-- Every status change, with when it happened and what showed it (for example a
-- Gmail message id and subject). Re-reading the same email adds nothing.
CREATE TABLE IF NOT EXISTS application_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    status TEXT NOT NULL,
    at TEXT NOT NULL,          -- when it happened (email date for email events)
    source TEXT NOT NULL,      -- user | tool | email
    evidence TEXT,             -- e.g. "gmail:<id> | <subject>"
    applied INTEGER NOT NULL,  -- 0 when ignored because it would move the status backwards
    recorded_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS events_dedupe
    ON application_events (job_id, status, evidence) WHERE evidence IS NOT NULL;
"""

APPLICATION_STATUSES = (
    "drafted",      # packet prepared, not yet opened in browser
    "filled",       # form filled in browser, awaiting human submit
    "submitted",    # submitted (by tool, the user, or a confirmation email)
    "assessment",   # online assessment / coding challenge sent
    "interviewing",
    "rejected",
    "offer",
    "skipped",      # user decided not to apply
)
# How far along each status is. Automatic updates (email, tool) only move forward,
# so a late "thanks for applying" email can't undo "interviewing". Rejections and
# offers always apply; the user can set anything.
STATUS_RANK = {"skipped": -1, "drafted": 0, "filled": 1, "submitted": 2, "assessment": 3,
               "interviewing": 4, "rejected": 5, "offer": 6}
EVENT_SOURCES = ("user", "tool", "email")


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
                       resume_path: str | None = None, at: str | None = None,
                       source: str = "user", evidence: str | None = None) -> dict[str, Any]:
    """Record a status change. Returns {"status", "changed", "duplicate"}.

    `at` is when it happened (default now). Non-user sources never move a status
    backwards; the event is still kept in the history, marked not applied."""
    if status not in APPLICATION_STATUSES:
        raise ValueError(f"status must be one of {APPLICATION_STATUSES}")
    if source not in EVENT_SOURCES:
        raise ValueError(f"source must be one of {EVENT_SOURCES}")
    ts = now()
    at = at or ts
    with connect() as c:
        if evidence and c.execute(
                "SELECT 1 FROM application_events WHERE job_id = ? AND status = ? AND evidence = ?",
                (job_id, status, evidence)).fetchone():
            row = c.execute("SELECT status FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            return {"status": row["status"] if row else None, "changed": False, "duplicate": True}

        row = c.execute("SELECT status, created_at, updated_at FROM applications WHERE job_id = ?",
                        (job_id,)).fetchone()
        current = row["status"] if row else None
        apply = (source == "user" or current is None or status in ("rejected", "offer")
                 or STATUS_RANK[status] > STATUS_RANK[current])
        c.execute("""INSERT INTO application_events (job_id, status, at, source, evidence,
                                                     applied, recorded_at)
                     VALUES (?, ?, ?, ?, ?, ?, ?)""",
                  (job_id, status, at, source, evidence, int(apply), ts))
        if row is None:
            c.execute("""INSERT INTO applications (job_id, status, cover_letter, answers, notes,
                                                   resume_path, created_at, updated_at)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                      (job_id, status, cover_letter, json.dumps(answers) if answers else None,
                       notes, resume_path, at, at))
        else:
            c.execute(
                """UPDATE applications SET
                     status = CASE WHEN ? THEN ? ELSE status END,
                     cover_letter = COALESCE(?, cover_letter),
                     answers = COALESCE(?, answers),
                     notes = COALESCE(?, notes),
                     resume_path = COALESCE(?, resume_path),
                     created_at = MIN(created_at, ?),
                     updated_at = CASE WHEN ? THEN MAX(updated_at, ?) ELSE updated_at END
                   WHERE job_id = ?""",
                (int(apply), status, cover_letter, json.dumps(answers) if answers else None,
                 notes, resume_path, at, int(apply), at, job_id))
    return {"status": status if apply else current, "changed": apply and status != current,
            "duplicate": False}


def application_events(job_id: str) -> list[dict[str, Any]]:
    with connect() as c:
        rows = c.execute("""SELECT status, at, source, evidence, applied FROM application_events
                            WHERE job_id = ? ORDER BY at, id""", (job_id,)).fetchall()
    return [{**dict(r), "applied": bool(r["applied"])} for r in rows]


def _norm_name(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def find_job_by_name(company: str, title: str) -> dict[str, Any] | None:
    """A stored job matching company and title (ignoring case and punctuation), preferring
    one that already has an application."""
    co, ti = _norm_name(company), _norm_name(title)
    with connect() as c:
        rows = c.execute("""SELECT j.*, a.status AS application_status FROM jobs j
                            LEFT JOIN applications a ON a.job_id = j.id""").fetchall()
    hits = [r for r in rows if _norm_name(r["company"]) == co and _norm_name(r["title"]) == ti]
    hits.sort(key=lambda r: r["application_status"] is None)
    return _job_row(hits[0]) if hits else None


def add_manual_job(company: str, title: str, url: str | None = None,
                   location: str | None = None) -> str:
    """Store a job applied to outside the watched boards (LinkedIn, referral, ...)."""
    jid = f"manual:{_norm_name(company)}:{_norm_name(title)}"
    with connect() as c:
        c.execute("""INSERT OR IGNORE INTO jobs (id, source, company, title, location, remote, url,
                                                 apply_url, description, posted_at, fetched_at,
                                                 skills, active)
                     VALUES (?, 'manual', ?, ?, ?, 0, ?, ?, NULL, NULL, ?, NULL, 0)""",
                  (jid, company, title, location, url, url, now()))
    return jid


def get_application(job_id: str) -> dict[str, Any] | None:
    with connect() as c:
        row = c.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["answers"] = json.loads(d["answers"]) if d["answers"] else {}
    return d


def list_applications(status: str | None = None, company: str | None = None) -> list[dict[str, Any]]:
    # applied_at: the first event showing it was actually sent (a drafted or filled form
    # hasn't been applied to yet).
    q = """SELECT a.job_id, a.status, a.notes, a.resume_path, a.created_at, a.updated_at,
                  (SELECT MIN(e.at) FROM application_events e WHERE e.job_id = a.job_id
                     AND e.status IN ('submitted', 'assessment', 'interviewing', 'rejected', 'offer')
                  ) AS applied_at,
                  j.company, j.title, j.url, j.source
           FROM applications a JOIN jobs j ON j.id = a.job_id"""
    args: tuple = ()
    if status:
        q += " WHERE a.status = ?"
        args = (status,)
    q += " ORDER BY a.updated_at DESC"
    with connect() as c:
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    if company:
        rows = [r for r in rows if _norm_name(company) in _norm_name(r["company"])]
    return rows
