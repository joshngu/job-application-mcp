"""Offline tests for parsing, skill extraction, ranking and answer matching."""

from pathlib import Path

import pytest

from job_mcp import apply, db, matching
from job_mcp.resume import extract_text, parse_resume
from job_mcp.text import extract_skills, strip_html

FIXTURE = Path(__file__).parent / "fixtures" / "sample_resume.txt"


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_MCP_HOME", str(tmp_path))


def test_parse_resume():
    p = parse_resume(extract_text(FIXTURE))
    assert p["name"] == "Jordan Rivera"
    assert (p["first_name"], p["last_name"]) == ("Jordan", "Rivera")
    assert p["email"] == "jordan.rivera@example.com"
    assert "linkedin.com/in/jordanrivera" in p["linkedin"]
    assert {"python", "go", "kubernetes", "kafka"} <= set(p["skills"])
    assert p["years_experience"] >= 5
    assert "Senior Software Engineer" in p["past_titles"]


def test_skill_extraction_avoids_english_false_positives():
    assert "go" not in extract_skills("Ready to go to market and go fast.")
    assert {"go", "python", "c++", "c#", "node.js"} <= set(
        extract_skills("Python, Go, C++, C# and node.js"))
    assert "java" not in extract_skills("JavaScript only")
    assert "excel" not in extract_skills("excellent communication")


def test_strip_html_double_encoded():
    assert strip_html("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;") == "Hello & welcome"


def _job(i, title, desc, location="New York, NY", remote=False):
    return {"id": f"t:{i}", "source": "greenhouse", "company": "acme", "title": title,
            "location": location, "remote": remote, "url": None, "apply_url": None,
            "description": desc, "posted_at": None}


def test_rank_orders_relevant_jobs_first():
    profile = parse_resume(extract_text(FIXTURE))
    profile["resume_text"] = extract_text(FIXTURE)
    profile["desired_titles"] = ["Backend Engineer"]
    profile["desired_locations"] = ["new york"]
    jobs = [
        _job(1, "Account Executive", "Sell our product. Quota, sales pipeline, CRM."),
        _job(2, "Backend Engineer", "Python, Go, Kafka, Kubernetes, PostgreSQL, AWS microservices."),
        _job(3, "Software Engineering Intern", "Python internship for students."),
        _job(4, "Backend Engineer", "Python, Kafka, AWS.", location="London, UK"),
    ]
    db.upsert_jobs(jobs)
    ranked = matching.rank(db.active_jobs(), profile)
    assert ranked[0]["job_id"] == "t:2"
    assert ranked[-1]["job_id"] == "t:1"
    order = [r["job_id"] for r in ranked]
    assert order.index("t:2") < order.index("t:4")  # location preference
    intern = next(r for r in ranked if r["job_id"] == "t:3")
    assert intern["why"]["seniority_note"]

    strict = matching.rank(db.active_jobs(), profile, location_strict=True)
    assert "t:4" not in [r["job_id"] for r in strict]


def test_exclude_keywords():
    profile = {"skills": [], "exclude_keywords": ["intern"], "resume_text": "python"}
    jobs = [_job(1, "Software Engineering Intern", "x"), _job(2, "Engineer", "python")]
    assert [r["job_id"] for r in matching.rank(jobs, profile)] == ["t:2"]


def test_answer_matching_direction():
    answers = {"Please select the country where you currently reside.": "US", "School": "MIT"}
    country = {"key": "1", "label": "Country*"}
    reside = {"key": "2", "label": "Please select the country where you currently reside. *"}
    school = {"key": "3", "label": "School*"}
    assert apply._match_answer(country, answers) is None
    assert apply._match_answer(reside, answers) == "US"
    assert apply._match_answer(school, answers) == "MIT"


def test_pick_option_aliases():
    assert apply._pick_option(["UK", "US", "Canada"], "United States") == "US"
    assert apply._pick_option(["Yes", "No"], "no") == "No"
    assert apply._pick_option(["Option A"], "zzz") is None


def test_standard_field_mapping():
    profile = {"name": "Jordan Rivera", "email": "j@x.com", "resume_path": "/r.pdf"}
    std = lambda label, kind="text": apply._standard_value({"label": label, "kind": kind}, profile)[0]
    assert std("Full name ✱") == "name"
    assert std("Name Pronunciation | How do you pronounce your name?") is None
    assert std("Email*") == "email"
    assert std("Resume/CV", "file") == "resume_path"
    assert std("Autofill from resume", "file") == "skip_autofill_upload"


def test_application_tracking():
    db.upsert_jobs([_job(1, "Engineer", "python")])
    db.upsert_application("t:1", "filled", cover_letter="hi")
    db.upsert_application("t:1", "submitted")
    a = db.get_application("t:1")
    assert a["status"] == "submitted" and a["cover_letter"] == "hi"
    with pytest.raises(ValueError):
        db.upsert_application("t:1", "bogus")


def test_as_choice_maps_booleans():
    assert apply._as_choice(True) == "Yes" and apply._as_choice(False) == "No"
    assert apply._as_choice("NYC") == "NYC"


def test_ashby_form_enumeration_and_fill():
    """Ashby Yes/No buttons, distinct-name checkbox fieldsets and CSS-only
    required markers must surface as required questions with the right labels."""
    import asyncio
    pw = pytest.importorskip("playwright.async_api")
    html = (Path(__file__).parent / "fixtures" / "ashby_form.html").read_text(encoding="utf-8")

    async def run():
        async with pw.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            fields = {f["label"]: f for f in await page.evaluate(apply._ENUMERATE_JS)}

            exp = fields["Do you have a minimum of 5 years of Software Engineering experience?"]
            assert exp["kind"] == "button_group" and exp["required"] is True
            assert [o["label"] for o in exp["options"]] == ["Yes", "No"]
            travel = fields["Open to occasional travel?"]
            assert travel["kind"] == "button_group" and travel["required"] is False

            loc = fields["Where are you located?"]
            assert loc["kind"] == "checkbox_group" and loc["required"] is True
            assert [o["label"] for o in loc["options"]] == ["NYC", "Open to relo to NYC", "Remote - US"]

            assert fields["Legal Name"]["required"] is True
            assert fields["Website/Github/etc."]["required"] is False
            assert fields["I agree to the terms"]["required"] is True
            assert "Yes" not in fields  # no option text mistaken for a question

            assert await apply._fill_field(page, exp, True) == "Yes"
            assert await page.locator("[data-field-path=q5] button >> nth=0").get_attribute("aria-pressed") == "true"
            assert await apply._fill_field(page, travel, "No") == "No"
            assert await apply._fill_field(page, loc, ["NYC"]) == "NYC"
            assert await page.locator("#loc-0").is_checked()
            assert not await page.locator("#loc-1").is_checked()
            await browser.close()

    asyncio.run(run())


def test_spring_season_is_not_a_skill():
    assert "spring" not in extract_skills("Expected Graduation: Spring 2027. Spring semester TA.")
    assert "spring" in extract_skills("Built services with Spring Boot and Java")


def test_titles_drop_right_aligned_location():
    text = ("Pat Lee\npat@x.com\nEXPERIENCE\nInvestment Technology Intern          Houston, TX\n"
            "Founder            Houston, TX\n"
            "Lead Technical Instructor                                          Houston, TX\n"
            "● Led code reviews as lead engineer for 150 students\n")
    assert parse_resume(text)["past_titles"] == [
        "Investment Technology Intern", "Founder", "Lead Technical Instructor"]


def test_experience_counts_month_ranges_and_skips_school_and_projects(monkeypatch):
    import datetime as dt
    from job_mcp import resume as resume_mod

    class Nov2026(dt.date):
        @classmethod
        def today(cls):
            return cls(2026, 11, 28)
    monkeypatch.setattr(resume_mod, "date", Nov2026)
    text = """Pat Lee
EDUCATION
State University        August 2023 - May 2027
EXPERIENCE
Acme             January 2026 - May 2026
Borel            September 2026 - Present
iCode            May 2025 - October 2025
PROJECTS
Search Agent     December 2024 - Present
"""
    # 5 + 3 + 6 months of work; school and project dates ignored
    assert resume_mod._years_of_experience(text) == 1.2
    assert resume_mod._years_of_experience("WORK\nAcme 2019 - 2022\n") == 3.0
    assert resume_mod._years_of_experience("WORK\nAcme 03/2020 - 02/2021\n") == 1.0


def test_exclude_keywords_match_whole_words():
    profile = {"skills": [], "exclude_keywords": ["intern", "staff"], "resume_text": "python"}
    jobs = [_job(1, "Software Engineering Intern", "x"), _job(2, "Summer Internship", "x"),
            _job(3, "International Payments Engineer", "python"), _job(4, "Staffing Platform Engineer", "python"),
            _job(5, "Staff Engineer", "x")]
    assert sorted(r["job_id"] for r in matching.rank(jobs, profile)) == ["t:3", "t:4"]


def test_resume_version_override_and_tracking(tmp_path):
    from job_mcp import server
    db.save_profile({"name": "Pat", "resume_path": "/default.pdf"})
    alt = tmp_path / "Pat_Data_Resume.pdf"
    alt.write_bytes(b"%PDF-1.4")
    assert server._profile_with_resume(None)["resume_path"] == "/default.pdf"
    assert server._profile_with_resume(str(alt))["resume_path"] == str(alt.resolve())
    with pytest.raises(ValueError):
        server._profile_with_resume(str(tmp_path / "missing.pdf"))
    assert [r["name"] for r in server.find_resumes(str(tmp_path))] == ["Pat_Data_Resume.pdf"]

    db.upsert_jobs([_job(1, "Engineer", "python")])
    db.upsert_application("t:1", "filled", resume_path=str(alt))
    db.upsert_application("t:1", "submitted")  # later status change keeps the resume
    assert db.get_application("t:1")["resume_path"] == str(alt)


def test_migration_adds_resume_column(tmp_path):
    import sqlite3
    old = sqlite3.connect(db.db_path())
    old.execute("CREATE TABLE applications (job_id TEXT PRIMARY KEY, status TEXT NOT NULL, cover_letter TEXT,"
                " answers TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    old.commit(); old.close()
    with db.connect() as c:
        assert "resume_path" in {r["name"] for r in c.execute("PRAGMA table_info(applications)")}


def test_workday_token_normalization():
    from job_mcp.sources import workday_token
    assert workday_token("https://salesforce.wd12.myworkdayjobs.com/External_Career_Site") == \
        "salesforce/wd12/External_Career_Site"
    assert workday_token("https://NVIDIA.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/x") == \
        "nvidia/wd5/NVIDIAExternalCareerSite"
    assert workday_token("salesforce/wd12/External_Career_Site") == "salesforce/wd12/External_Career_Site"
    with pytest.raises(ValueError):
        workday_token("https://boards.greenhouse.io/stripe")


def _no_waiting(monkeypatch):
    from job_mcp import sources
    waits = []

    async def fake_sleep(sec):
        waits.append(sec)
    monkeypatch.setattr(sources.asyncio, "sleep", fake_sleep)
    sources._workday_calls.clear()
    return waits


def test_fetch_workday_lists_without_detail_requests(monkeypatch):
    import asyncio, json as _json
    import httpx
    from job_mcp import sources
    _no_waiting(monkeypatch)
    monkeypatch.setattr(sources, "WORKDAY_RATE", (1000, 60.0))
    posts = [{"title": f"Engineer {i}", "externalPath": f"/job/NY/Engineer-{i}_JR{i}",
              "locationsText": "Remote - US" if i == 0 else "New York, NY", "postedOn": "Posted Today"}
             for i in range(45)]
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith("/jobs"), "listing only; no detail requests"
        body = _json.loads(req.content)
        seen.append((body["searchText"], body["offset"]))
        return httpx.Response(200, json={"total": 45 if body["offset"] == 0 else 0,
                                         "jobPostings": posts[body["offset"]:body["offset"] + 20]})

    async def run(known=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await sources.fetch_workday(c, "acme/wd1/Careers", ["software engineer"], known)

    jobs = asyncio.run(run())
    assert seen == [("software engineer", 0), ("software engineer", 20)]  # 2 pages max
    assert len(jobs) == 40
    j0 = jobs[0]
    assert j0["id"] == "workday:acme:Engineer-0_JR0" and j0["remote"] is True
    assert j0["url"] == "https://acme.wd1.myworkdayjobs.com/Careers/job/NY/Engineer-0_JR0"
    assert j0["apply_url"].endswith("/Engineer-0_JR0/apply") and j0["description"] is None

    stored = {**j0, "description": "Python and SQL"}
    again = asyncio.run(run({j0["id"]: stored}))
    assert again[0]["description"] == "Python and SQL"  # earlier details kept


def test_fetch_workday_detail(monkeypatch):
    import asyncio
    import httpx
    from job_mcp import sources
    _no_waiting(monkeypatch)

    def handler(req):
        assert req.url.path == "/wday/cxs/acme/Careers/job/NY/Engineer-0_JR0"
        return httpx.Response(200, json={"jobPostingInfo": {
            "title": "Engineer 0", "location": "New York", "additionalLocations": ["Austin"],
            "remoteType": "Remote", "jobDescription": "<p>Python &amp; SQL</p>", "startDate": "2026-11-20",
            "externalUrl": "https://acme.wd1.myworkdayjobs.com/Careers/job/NY/Engineer-0_JR0"}})

    job = {"id": "workday:acme:Engineer-0_JR0", "source": "workday", "company": "acme",
           "title": "Engineer 0", "location": "2 Locations", "remote": False, "description": None,
           "url": "https://acme.wd1.myworkdayjobs.com/Careers/job/NY/Engineer-0_JR0"}

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await sources.fetch_workday_detail(c, job)
    d = asyncio.run(run())
    assert d["description"] == "Python & SQL" and d["location"] == "New York; Austin" and d["remote"] is True


def test_workday_throttle_and_backoff(monkeypatch):
    import asyncio
    import httpx
    from job_mcp import sources
    waits = _no_waiting(monkeypatch)
    hits = {"n": 0}

    def handler(req):
        hits["n"] += 1
        if hits["n"] <= 2:
            return httpx.Response(429, headers={"retry-after": "7"} if hits["n"] == 1 else {})
        return httpx.Response(200, json={"total": 0, "jobPostings": []})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await sources.fetch_workday(c, "acme/wd1/Careers")
    assert asyncio.run(run()) == []
    assert waits == [7.0, 40]  # Retry-After honoured, then exponential backoff

    # A burst beyond 4 requests a minute waits instead of hammering the site.
    waits.clear()
    sources._workday_calls.clear()
    monkeypatch.setattr(sources.time, "monotonic", lambda: 1000.0)
    async def burst():
        for _ in range(4):
            await sources._throttle("acme.wd1.myworkdayjobs.com")
        sources._workday_calls["acme.wd1.myworkdayjobs.com"][0] -= 61  # oldest call ages out
        await sources._throttle("acme.wd1.myworkdayjobs.com")
    asyncio.run(burst())
    assert waits == []  # under the limit once the oldest call is outside the window


def test_workday_token_keeps_case_in_watchlist():
    db.add_companies("workday", ["salesforce/wd12/External_Career_Site"])
    db.add_companies("greenhouse", ["Stripe"])
    assert {c["token"] for c in db.list_companies()} == {"salesforce/wd12/External_Career_Site", "stripe"}


def test_workday_jobs_are_assisted_not_auto():
    from job_mcp import server
    db.save_profile({"skills": ["python"], "resume_text": "python engineer", "desired_titles": ["Engineer"]})
    wd = {**_job(9, "Engineer", "python"), "id": "workday:acme:JR9", "source": "workday"}
    db.upsert_jobs([wd, {**_job(8, "Engineer", "python"), "source": "remotive", "id": "remotive:8"}])
    ranked = server.rank_jobs(applyable_only=True)
    assert [(r["job_id"], r["apply_mode"]) for r in ranked] == [("workday:acme:JR9", "assisted")]


def test_pending_details_get_typical_text_and_skill_scores():
    profile = {"skills": ["python", "sql"], "resume_text": "python sql data pipelines",
               "desired_titles": ["Data Engineer"]}
    described = [_job(i, "Backend Engineer", "python sql data pipelines etl") for i in range(5)]
    pending = {**_job(9, "Data Engineer", ""), "description": None, "skills": None}
    ranked = {r["job_id"]: r for r in matching.rank(described + [pending], profile)}
    p, d = ranked["t:9"], ranked["t:0"]
    assert p["why"]["estimated"] == ["text", "skills"]
    assert p["why"]["components"]["text"] == d["why"]["components"]["text"]  # median of described
    assert p["score"] > d["score"]  # same typical fit, better title: ranks above, not at the bottom

    # With too few described postings, fall back to a modest default instead of one job's score.
    few = {r["job_id"]: r for r in matching.rank(described[:1] + [pending], profile)}
    assert few["t:9"]["why"]["components"]["skills"] == 0.3


def test_remote_respects_country():
    us = {"location": "Houston, TX", "remote_ok": True, "desired_locations": ["New York"]}
    remote = lambda loc: {"remote": True, "location": loc}
    assert matching._location_score(remote("Argentina - Remote"), us) == 0.0
    assert matching._location_score(remote("Remote - EMEA"), us) == 0.0
    assert matching._location_score(remote("Remote - US"), us) == 1.0
    assert matching._location_score(remote("Remote (United States or Canada)"), us) == 1.0
    assert matching._location_score(remote("Remote"), us) == 1.0          # unrestricted
    assert matching._location_score(remote("Remote - Indiana"), us) == 1.0  # not India
    assert matching._location_score(remote("Remote - Canada"), {**us, "countries": ["Canada"]}) == 1.0
    assert matching._location_score(remote("Argentina - Remote"), {"remote_ok": True}) == 1.0  # unknown user country


def test_removing_a_company_hides_its_jobs():
    db.add_companies("ashby", ["ramp"])
    db.upsert_jobs([{**_job(1, "Engineer", "python"), "source": "ashby", "company": "ramp", "id": "ashby:ramp:1"},
                    {**_job(2, "Engineer", "python"), "source": "ashby", "company": "other", "id": "ashby:other:2"}])
    db.remove_companies("ashby", ["ramp"])
    assert [j["id"] for j in db.active_jobs()] == ["ashby:other:2"]


def test_skill_coverage_is_smoothed_for_tiny_samples():
    profile = {"skills": ["sales", "python", "sql", "react", "aws", "docker"], "resume_text": "x"}
    recruiter = {**_job(1, "Recruiter", "sales"), "skills": ["sales"]}
    engineer = {**_job(2, "Engineer", "x"), "skills": ["python", "sql", "react", "aws", "docker"]}
    by_id = {r["job_id"]: r["why"]["components"]["skills"] for r in matching.rank([recruiter, engineer], profile)}
    assert by_id["t:1"] < by_id["t:2"]           # 1 of 1 is weaker evidence than 5 of 5
    assert by_id["t:1"] == pytest.approx(0.475, abs=0.01)  # components are rounded; (1 + 0.3*3) / (1 + 3)


def test_placeholder_location_is_unknown_not_a_miss():
    prof = {"desired_locations": ["New York"], "remote_ok": True}
    assert matching._location_score({"location": "2 Locations"}, prof) == 0.5
    assert matching._location_score({"location": "Austin, TX"}, prof) == 0.0
    assert matching._location_score({"location": "New York, NY"}, prof) == 1.0


def test_picker_refuses_ambiguous_matches():
    opts = ["Sam Houston State University", "University of Houston - Clear Lake",
            "University of Houston - Downtown", "University of Houston - Main Campus"]
    assert apply._pick_option(opts, "University of Houston") is None
    assert apply._pick_option(opts, "University of Houston - Main Campus") == "University of Houston - Main Campus"
    assert apply._pick_option(["Yes", "No"], "Yes") == "Yes"
    assert apply._pick_option(["Houston, Texas, United States", "Houston, Scotland, United Kingdom"],
                              "Houston, TX") == "Houston, Texas, United States"
    fail = apply._failure({"label": "School", "kind": "select", "options": opts}, "University of Houston")
    assert len(fail["ambiguous"]["University of Houston"]) == 3
    fail = apply._failure({"label": "Grad", "kind": "combobox", "_seen": ["Spring 2027", "Fall 2027"]}, "May 2027")
    assert fail == {"field": "Grad", "options": ["Spring 2027", "Fall 2027"]}


def test_find_resumes_collapses_browser_copies(tmp_path):
    import os, time
    from job_mcp import server
    for i, name in enumerate(["Resume.pdf", "Resume (1).pdf", "Resume (2).pdf", "Copy of Resume (2) (1).pdf",
                              "Palantir_FDE_Resume.pdf", "Palantir_FDE_Resume (1).pdf"]):
        f = tmp_path / name
        f.write_bytes(b"%PDF")
        os.utime(f, (time.time() + i, time.time() + i))
    got = {r["name"]: r["copies"] for r in server.find_resumes(str(tmp_path))}
    assert got == {"Palantir_FDE_Resume (1).pdf": 1, "Copy of Resume (2) (1).pdf": 3}


def test_suggestion_only_text_box_picks_a_suggestion():
    import asyncio
    pw = pytest.importorskip("playwright.async_api")
    html = (Path(__file__).parent / "fixtures" / "lever_location.html").read_text(encoding="utf-8")

    async def run():
        async with pw.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            fields = {f["label"]: f for f in await page.evaluate(apply._ENUMERATE_JS)}
            loc = next(f for label, f in fields.items() if label.startswith("Current location"))
            name = next(f for label, f in fields.items() if label.startswith("Full name"))
            assert await apply._fill_field(page, name, "Pat Lee") == "Pat Lee"   # plain box unaffected
            assert await apply._fill_field(page, loc, "Houston, TX") == "Houston, TX, USA"
            assert loc.get("_suggested") is True
            assert await page.locator("#location-input").input_value() == "Houston, TX, USA"
            await browser.close()

    asyncio.run(run())


def test_current_company_from_present_role():
    from job_mcp.resume import _current_company
    joshua_like = """EXPERIENCE
Rice Management Company             January 2026 - May 2026
Investment Technology Intern          Houston, TX
Borel Creative Services             September 2026 - Present
Founder            Houston, TX
PROJECTS
Diligence Search Agent | Python                 December 2025 - Present
"""
    assert _current_company(joshua_like) == "Borel Creative Services"
    assert _current_company(extract_text(FIXTURE)) == "Acme Payments"  # "Title - Company" above dates
    assert _current_company("EXPERIENCE\nAcme  2019 - 2021\n") is None


def test_wait_for_workday_signin():
    import asyncio
    pw = pytest.importorskip("playwright.async_api")
    html = (Path(__file__).parent / "fixtures" / "workday_signin.html").read_text(encoding="utf-8")

    async def run():
        async with pw.async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await browser.new_page()
            await page.set_content(html)
            apply._sessions["workday:acme:JR1"] = apply.Session(page, {"id": "workday:acme:JR1"}, [])
            try:
                # Password inputs are never enumerated, so they can't be filled or reported.
                assert all(f["kind"] != "password" and "password" not in f["label"].lower()
                           for f in await page.evaluate(apply._ENUMERATE_JS))

                r = await apply.wait_for_signin("workday:acme:JR1", 1)
                assert r["signed_in"] is False and "create the account or sign in" in r["next"]

                await page.evaluate("toVerify()")
                r = await apply.wait_for_signin("workday:acme:JR1", 1)
                assert r["signed_in"] is False and "email verification" in r["next"]

                await page.evaluate("setTimeout(toStep2, 500)")  # user finishes while we wait
                r = await apply.wait_for_signin("workday:acme:JR1", 10)
                assert r["signed_in"] is True and "My Information" in r["step"]
            finally:
                apply._sessions.pop("workday:acme:JR1", None)
                await browser.close()

    asyncio.run(run())


def test_state_abbreviation_matches_state_preference():
    prof = {"desired_locations": ["houston", "texas"], "remote_ok": True}
    assert matching._location_score({"location": "Dallas, TX"}, prof) == 1.0
    assert matching._location_score({"location": "Omaha, NE"}, prof) == 0.0


def test_big_experience_gap_is_penalised_harder():
    junior = {"title": "Engineer", "description": "Requires 10+ years of experience."}
    near = {"title": "Engineer", "description": "Requires 3+ years of experience."}
    assert matching._seniority_factor(junior, 1.2)[0] == 0.3
    assert matching._seniority_factor(near, 1.2)[0] == 0.82
