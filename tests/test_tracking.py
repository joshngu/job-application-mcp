"""Application tracking: logging from anywhere, status history, email updates."""

import pytest

from job_mcp import db, server


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_MCP_HOME", str(tmp_path))


def _board_job():
    db.upsert_jobs([{"id": "ashby:ramp:1", "source": "ashby", "company": "ramp",
                     "title": "Software Engineer Intern", "location": "New York", "remote": False,
                     "url": "u", "apply_url": "u/apply", "description": "python", "posted_at": None}])


def test_log_application_reuses_a_matching_job_or_stores_a_manual_one():
    _board_job()
    r = server.log_application("Ramp", "Software Engineer, Intern", applied_on="2026-09-02")
    assert r["matched_existing_job"] and r["job_id"] == "ashby:ramp:1"

    r = server.log_application("Jane Street", "Software Engineer Intern", applied_on="2026-08-15")
    assert not r["matched_existing_job"] and r["job_id"] == "manual:janestreet:softwareengineerintern"
    apps = {a["job_id"]: a for a in server.list_applications()}
    assert apps[r["job_id"]]["applied_on"] == "2026-08-15"
    assert apps[r["job_id"]]["status"] == "submitted"
    # manual entries never appear in job rankings
    assert all(j["source"] != "manual" for j in db.active_jobs())


def test_email_updates_move_forward_only_and_are_deduplicated():
    log = server.log_application("Acme", "Data Engineer Intern", applied_on="2026-09-01",
                                 source="email", evidence="gmail:a1 | Thanks for applying")
    jid = log["job_id"]
    server.update_application(jid, "interviewing", at="2026-09-20", source="email",
                              evidence="gmail:a2 | Interview invitation")
    # a late confirmation email must not undo "interviewing"
    r = server.update_application(jid, "submitted", at="2026-09-21", source="email",
                                  evidence="gmail:a3 | Application received")
    assert r["status"] == "interviewing" and r["result"]["changed"] is False
    # re-reading the same email records nothing new
    r = server.update_application(jid, "interviewing", at="2026-09-20", source="email",
                                  evidence="gmail:a2 | Interview invitation")
    assert r["result"]["duplicate"] is True
    # rejections always apply
    r = server.update_application(jid, "rejected", at="2026-10-01", source="email",
                                  evidence="gmail:a4 | Update on your application")
    assert r["status"] == "rejected"

    events = server.application_history(jid)["events"]
    assert [(e["status"], e["applied"]) for e in events] == [
        ("submitted", True), ("interviewing", True), ("submitted", False), ("rejected", True)]
    app = server.application_history(jid)["application"]
    assert app["created_at"].startswith("2026-09-01") and app["updated_at"].startswith("2026-10-01")


def test_user_can_set_any_status_and_tool_refills_dont_regress():
    _board_job()
    db.upsert_application("ashby:ramp:1", "submitted")
    r = db.upsert_application("ashby:ramp:1", "filled", source="tool")  # re-filling the form later
    assert r["status"] == "submitted"
    r = db.upsert_application("ashby:ramp:1", "drafted")  # explicit user choice wins
    assert r["status"] == "drafted"


def test_summary_and_follow_ups():
    server.log_application("Old Co", "Engineer", applied_on="2026-08-05")      # silent for months
    server.log_application("New Co", "Engineer")                               # applied today
    jid = server.log_application("Heard Co", "Engineer", applied_on="2026-08-10")["job_id"]
    server.update_application(jid, "assessment", at="2026-08-20", source="email", evidence="gmail:x")
    s = server.application_summary()
    assert s["applied"] == 3 and s["heard_back"] == 1 and s["response_rate"] == 0.33
    assert [f["company"] for f in s["follow_ups"]] == ["Old Co"]
    assert s["by_status"] == {"submitted": 2, "assessment": 1}


def test_email_sync_instructions_tool():
    from datetime import date, timedelta
    text = server.email_sync_instructions()
    since = (date.today() - timedelta(days=2)).strftime("%Y/%m/%d")
    assert f"after:{since}" in text and "only READ email" in text
    assert "after:2026/08/01" in server.email_sync_instructions("2026/08/01")
