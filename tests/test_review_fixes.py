"""Fixes from a real session's bug list (2026-11-28): errors, ranking notes, tracking
dates, cover letters, Workday resume upload, background discovery."""

import asyncio

import pytest

from job_mcp import apply, db, matching, server
from job_mcp.resume import _graduation_date


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_MCP_HOME", str(tmp_path))


def test_tool_errors_reach_the_model():
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="Unknown job_id 'nope'"):
        server.application_history("nope")
    with pytest.raises(ToolError, match="Unknown job_id"):
        asyncio.run(server.get_job("nope"))


@pytest.mark.parametrize("text, years", [
    ("Requirements\n - 3+ years of experience with SQL", 3),
    ("You have 5–10 years of relevant professional experience.", 5),
    ("Minimum of 4 years in a trading role.", 4),
    ("at least 5 years of work-related experience", 5),
    ("For over 100 years, the ACLU has worked to defend rights.", None),
    ("Shaping the next 25 years of technology.", None),
    ("A 2-year rotational program for new graduates.", None),
    ("Intro. " * 900 + "Qualifications: 6+ years experience in data engineering.", 6),  # past 4000 chars
    ("- 10+ years developing and maintaining consumer-grade apps", 10),
    # every required line applies, so the largest is the bar
    ("What We're Looking For\n- 5–10 years with ION Openlink Endur\n- 2+ years of power trading", 5),
    # preferred qualifications don't raise it
    ("Requirements\n- 2+ years of SQL\nPreferred Qualifications\n- 7+ years in fintech", 2),
    ("- 3+ years of Python\n- 6+ years in banking is a plus", 3),
])
def test_required_years(text, years):
    assert matching.required_years(text) == years


def test_experience_note_even_without_profile_years():
    job = {"title": "Engineer", "description": "Requires 5+ years of experience."}
    assert matching._seniority_factor(job, None) == (
        1.0, "asks for 5+ yrs (your experience isn't in the profile)")
    assert matching._seniority_factor(job, 1.2)[1] == "asks for 5+ yrs, you have ~1.2"


def test_graduation_window():
    fits = "Open to students graduating between December 2026 and June 2027."
    misses = "Candidates must be graduating in 2028 or 2029."
    assert matching.graduation_fit(fits, 2027) == (1.0, "graduation window fits (2027)")
    assert matching.graduation_fit(misses, 2027) == (0.5, "asks for 2028/2029 graduates, you graduate 2027")
    assert matching.graduation_fit("Summer 2027 internship.", 2027) == (1.0, None)
    assert _graduation_date("University of Houston   Expected Graduation: Spring 2027") == "2027-05"
    assert _graduation_date("B.S. Computer Science, Expected May 2026") == "2026-05"
    assert _graduation_date("Class of 2028") == "2028-05"
    assert _graduation_date("Work 2019 - 2022") is None


def test_city_without_state_matches_state_preference():
    prof = {"desired_locations": ["texas", "TX"], "remote_ok": False}
    assert matching._location_score({"location": "Austin"}, prof) == 1.0
    assert matching._location_score({"location": "Remote - Austin Metro"}, prof) == 1.0
    assert matching._location_score({"location": "Chicago, IL"}, prof) == 0.0
    # "tx" is matched as a word, not inside one
    assert matching._location_score({"location": "Ontx Labs, Ontario"}, {"desired_locations": ["tx"]}) == 0.0


def test_text_score_of_one_posting_uses_the_corpus():
    prof = {"resume_text": "python sql data pipelines airflow analytics dashboards", "skills": ["python"]}
    job = {"id": "a", "source": "greenhouse", "title": "Data Engineer",
           "description": "Build data pipelines in python and sql with airflow."}
    others = [{"id": f"o{i}", "source": "greenhouse", "title": "Sales Lead",
               "description": f"Own enterprise sales territory number {i}, quota, pipeline."}
              for i in range(20)]
    alone = matching.rank([job], prof)[0]["why"]["components"]["text"]
    with_corpus = matching.rank([job], prof, corpus=others + [job])[0]["why"]["components"]["text"]
    assert alone == 0.0 and with_corpus > 0.2


def test_exact_city_beats_a_longer_name():
    opts = ["South Houston, Texas, United States", "Houston, Texas, United States"]
    assert apply._pick_option(opts, "Houston, TX") == "Houston, Texas, United States"
    # still refuses a real tie
    assert apply._pick_option(["University of Houston - Main Campus", "University of Houston - Clear Lake"],
                              "University of Houston") is None


def test_cover_letter_name_follows_the_resume():
    job = {"id": "greenhouse:drweng:1", "company": "drweng"}
    assert apply.cover_letter_name(job, {"resume_path": "C:/x/JoshuaN_Resume (12).pdf"}) == \
        "JoshuaN_CoverLetter_Drweng.docx"
    assert apply.cover_letter_name(job, {"resume_path": "/h/.job-mcp/resume.pdf",
                                         "first_name": "Pat", "last_name": "Lee"}) == \
        "PatL_CoverLetter_Drweng.docx"


def test_cover_letter_field_is_not_listed_as_auto_filled():
    fields = [{"key": "f1", "label": "Cover Letter", "kind": "file", "required": False},
              {"key": "f2", "label": "Resume/CV", "kind": "file", "required": True}]
    pub = {f["key"]: f for f in apply._public_fields(fields, {"resume_path": "/r.pdf"})}
    assert "auto" not in pub["f1"] and pub["f1"]["cover_letter"] is True
    assert pub["f2"]["auto"] == "resume_path='/r.pdf'"


def test_applied_on_only_once_sent_and_in_local_time():
    db.upsert_jobs([{"id": "ashby:ramp:1", "source": "ashby", "company": "ramp", "title": "SWE Intern",
                     "location": "NY", "remote": False, "url": "u", "apply_url": "u", "description": "x",
                     "posted_at": None}])
    db.upsert_application("ashby:ramp:1", "filled", source="tool", at="2026-11-29T00:04:51+00:00")
    assert server.list_applications()[0]["applied_on"] is None
    db.upsert_application("ashby:ramp:1", "submitted", at="2026-11-29T00:30:00+00:00")
    from datetime import datetime
    local = datetime.fromisoformat("2026-11-29T00:30:00+00:00").astimezone().date().isoformat()
    assert server.list_applications()[0]["applied_on"] == local
    assert server._local_date("2026-08-15") == "2026-08-15"


def test_compact_paged_ranking():
    db.save_profile({"name": "Pat", "desired_titles": ["data engineer"], "skills": ["python"],
                     "resume_text": "python data"})
    db.upsert_jobs([{"id": f"greenhouse:x:{i}", "source": "greenhouse", "company": "x",
                     "title": f"Data Engineer {i}", "location": "NY", "remote": False, "url": "u",
                     "apply_url": "u", "description": "python data. Requires 5+ years of experience.",
                     "posted_at": None} for i in range(30)])
    rows = server.rank_jobs(limit=25)
    assert len(rows) == 25 and set(rows[0]) <= {"job_id", "score", "title", "company", "location",
                                                 "apply_mode", "notes", "details_pending"}
    assert "5+ yrs" in rows[0]["notes"]
    assert len(server.rank_jobs(limit=25, offset=25)) == 5
    assert "why" in server.rank_jobs(limit=5)[0]
    assert len(server.rank_jobs(limit=50, title_contains="engineer 1")) == 11  # 1, 10-19


def test_discovery_runs_in_background_and_saves_each_board(monkeypatch):
    from job_mcp import sources
    gate = asyncio.Event()

    async def fake_boards(boards, workday_queries=None, workday_known=None, on_board=None):
        await on_board("greenhouse", "fast", [{
            "id": "greenhouse:fast:1", "source": "greenhouse", "company": "fast", "title": "Analyst",
            "location": "Houston", "remote": False, "url": "u", "apply_url": "u",
            "description": "sql", "posted_at": None}])
        await gate.wait()  # a slow Workday board
        return {}, {"workday:slow": "TimeoutError"}

    monkeypatch.setattr(sources, "fetch_boards", fake_boards)
    monkeypatch.setattr(server, "DISCOVER_WAIT_S", 0.2)
    db.add_companies("greenhouse", ["fast"])
    db.add_companies("workday", ["slow/wd1/Site"])

    async def run():
        r = await server.discover_jobs(include_remotive=False)
        assert r["state"] == "running" and r["done_boards"] == ["greenhouse:fast"]
        assert [j["id"] for j in db.active_jobs()] == ["greenhouse:fast:1"]  # already saved
        gate.set()
        await server._discovery["task"]
        s = server.discovery_status()
        assert s["state"] == "done" and s["errors"] == {"workday:slow": "TimeoutError"}

    asyncio.run(run())
    server._discovery.clear()


def test_fill_application_on_workday_attaches_resume(tmp_path):
    pw = pytest.importorskip("playwright.async_api")
    resume = tmp_path / "Pat_Resume.pdf"
    resume.write_bytes(b"%PDF-1.4")
    html = """<div data-automation-id="progressBarActiveStep">current step 1 of 6 Autofill with Resume</div>
              <button data-automation-id="select-files">Select file</button>
              <input data-automation-id="file-upload-input-ref" type="file" style="display:none">"""

    async def run():
        async with pw.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            job = {"id": "workday:acme:JR1", "company": "acme"}
            apply._sessions[job["id"]] = apply.Session(page, job, [])
            try:
                r = await apply.fill_assisted(job, {"resume_path": str(resume)})
                assert r["uploaded"] == "Pat_Resume.pdf" and "Autofill with Resume" in r["step"]
                assert await page.evaluate(
                    "document.querySelector('input[type=file]').files[0].name") == "Pat_Resume.pdf"
                r = await apply.fill_assisted(job, {"resume_path": str(resume)})
                assert r["note"] == "already attached on this step"
            finally:
                apply._sessions.pop(job["id"], None)
                await browser.close()

    asyncio.run(run())
