# Decision log

Every product decision Joshua has made on this project, newest last, with the thinking behind it.

Each entry has:

- **Decision:** what was decided.
- **Why:** the reason Joshua gave. When he didn't give one, the entry says *not stated* and gives the surrounding context instead. Reasons are never made up after the fact.
- **What changed:** what was built, configured or pushed as a result.
- **Status:** done, in place, or open.

Personal details (work authorization, contact details, school records) are deliberately left out. They live in the local profile (`~/.job-mcp/`), not the repo.

---

## Founding design choices

These came with the initial commit (`a372b00`). The reasons are the ones the README gives.

### D0.1: Use the public job-board APIs of Greenhouse, Lever and Ashby, plus Remotive
- **Why (README):** No API keys are needed, and these are the systems most tech companies use. LinkedIn and Indeed prohibit scraping and automated applying.
- **Status:** In place. Workday was added later (D9).

### D0.2: Rank jobs locally with an explainable score
- **Why (README):** Free and fast, and every score explains itself (matched and missing skills). The AI model then reads the top postings in full.
- **What it is:** Text similarity 40%, skill coverage 30%, title match 20%, location fit 10%, with a seniority penalty.
- **Status:** In place, adjusted by D10 and D11.

### D0.3: Apply by filling the company's own hosted form in a visible browser
- **Why (README):** ATS submission APIs need the employer's key, so filling the hosted form is the only general route.
- **Status:** In place.

### D0.4: Never submit without explicit approval
- **Why (README):** "It's your name on the application." CAPTCHAs and unusual widgets need a human anyway.
- **What it is:** `submit=false` by default. Tool instructions forbid submitting without approval, and the server refuses while required fields are empty.
- **Status:** In place. A gap in the required-field check was found and fixed in D7.

### D0.5: The AI model makes the judgment calls; the server does the mechanics
- **Why (README):** The model confirms preferences, picks jobs, and writes cover letters and answers. The server parses, fetches, scores, automates the browser and tracks.
- **Status:** In place. This is what made D2 and D5 possible without code changes.

---

## 2026-11-28

### D1: Draw a simple black-and-white diagram of the product flow
- **Why:** Not stated.
- **What changed:** A private diagram artifact showing the 8 steps (Resume, Profile, Discover, Rank, Tailor, Fill form, Approve, Track). The border style shows who does each step: solid for the server, dashed for the AI model, thick for you.
- **Status:** Done. Later relabelled by D2 and D5.

### D2: Have Gemini (through Google Antigravity) handle profile updates and tailoring instead of Claude
- **Why:** Not stated. The context was using an existing Gemini Pro account.
- **What changed:** No code. The server works with whichever model is connected (D0.5), so Antigravity was registered as a client in `~/.gemini/config/mcp_config.json`.
- **Implication accepted:** Whichever model is connected does *all* judgment steps, not only profile and tailoring. Splitting steps between two models would need a Gemini API key.
- **Status:** The config is still in place. Superseded for now by D5.

### D3: Set up the Python environment and update the diagram for Gemini
- **Why:** Not stated. It was needed for D2, because the server couldn't start without `.venv`.
- **What changed:** Created `.venv` with Python 3.13, installed the package and Playwright's Chromium, and changed the diagram labels to Gemini.
- **Status:** Done.

### D4: Have Claude finish the Antigravity setup after installing it
- **Why:** Stated as "do everything else for me".
- **What changed:** Wrote the MCP server entry into Antigravity's config and confirmed the server starts and lists its tools.
- **Status:** Done.

### D5: Use Claude Opus "for now" instead of Gemini
- **Why:** Not stated. "For now" suggests it may be temporary.
- **What changed:** No code. The diagram was relabelled to Opus. The Antigravity config was kept, so switching back to Gemini is just a model choice.
- **Status:** In place.

### D6: Test the product end to end
- **Why:** Not stated.
- **What changed:** Ran the full flow on a sample resume. Found that Ashby's required Yes/No questions weren't detected, so a submission could have gone through with them blank.
- **Status:** Done. That led to D7.

### D7: Fix the required-question bug, rerun the test, and use my real, accurate information
- **Why:** Stated as "make sure my information is accurate".
- **What changed:**
  - Detect Yes/No button questions, location checklists, and asterisks that only exist in CSS.
  - Use the real resume rather than the sample.
  - Fix inaccuracies the test exposed:
    - "Spring 2027" was read as the Spring framework.
    - Locations were stuck to job titles.
    - A previous person's preferences carried over to a new resume.
- **Decisions inside this one:**
  - Which resume file to use.
  - Work authorization and sponsorship answers.
  - Relocation preference.

  All were confirmed in conversation and kept out of this file.
- **Status:** Done.

### D8: Fix three of the product's assumptions
- **Context:** Asked for a list of every assumption the product makes. Out of about 30 listed, chose these three to fix:
  1. **One resume for every job.** Now each application can pick a version, and the version used is recorded.
  2. **Experience only counted year–year ranges.** Now month ranges like "Jan 2026 – May 2026" count, and Education and Projects dates don't.
  3. **Excluding "intern" also removed "International".** Exclusions now match whole words.
- **Why:** Not stated. These were the three flagged as most likely to hurt the search, given 87 tailored resumes and month-dated internships.
- **Status:** Done.

### D9: Support Workday
- **Why:** Not stated. Many large employers use Workday.
- **What changed:**
  - Job discovery from Workday's public search API.
  - Descriptions are fetched on demand.
  - Requests are throttled to 4 a minute, because Workday blocks at about 5.
  - Workday applications are **assisted**, not automatic: they open in the browser for you to complete.
- **Thinking:** Each company requires its own Workday account and a 6-page wizard, so applying can't work like the one-page forms.
- **Status:** Done. Automatic filling of Workday pages is still open (see Open questions).

### D10: Fix three ranking issues, then commit
- **Why:** Not stated. They were the open problems reported after D9.
- **What changed:**
  - Workday jobs without a description get an estimated fit instead of zero.
  - Remote jobs limited to other countries ("Argentina – Remote") no longer count as remote.
  - Removing a company hides its jobs.
- **Status:** Done (`63f96c6`).

### D11: Test the product again with real data
- **Why:** Not stated.
- **What changed:** A full run across Greenhouse, Lever, Ashby and Workday found 8 bugs, all fixed (`82ed673`). Among them:
  - A different University of Houston campus was picked by mistake.
  - Location fields were falsely reported as filled.
  - Lever's resume reader overwrote answers.
  - Duplicate resume files hid tailored versions.
- **Status:** Done.

### D12: Record the current company correctly
- **Why:** Lever's resume reader guessed an internship that had already ended.
- **What changed:** The resume parser now takes the current company from the role dated "– Present", and the profile value overrides site guesses.
- **Status:** Done.

### D13: Push the work to GitHub
- **Why:** Not stated.
- **What changed:** Pushed the `workday-resume-versions-fixes` branch.
- **Status:** Superseded by D14.

### D14: Handle Workday account creation, passwords and email verification yourself, while Claude waits
- **Why:** Stated as "I will do all of that work and you will wait for me to finish."
- **What changed:**
  - `wait_for_signin` watches the open browser window until Workday moves past sign-in, and reports what it's waiting for.
  - Password fields are never read or filled.
- **Note:** Claude proposed watching the browser instead of your inbox. The browser shows when you've actually finished, and it keeps your email private. You didn't object, but you didn't explicitly confirm either.
- **Status:** Done (`af66b81`).

### D15: Push everything straight to `main` and skip branches
- **Why:** Stated as "Just like push everything to origin, fuck the branch." It's a solo project, and branches and pull requests are overhead.
- **What changed:** Fast-forwarded `main` to include all the work and pushed it. Going forward, work lands on `main` when you ask for a commit or push.
- **Status:** In place.

### D16: Keep this decision log
- **Why:** Stated as "notes every single decision I make and the thinking behind it."
- **What changed:** This file. New decisions get added here as they're made.
- **Status:** In place.

### D17: Use the server from your Claude account through Claude Code and the Claude desktop app
- **Why:** Stated as "Since it's an MCP, I can just use it in my Claude account, right?", followed by "set it up for Claude Code. Desktop app."
- **Thinking:** It's a local server. It needs your Python environment, a visible browser and your Downloads folder, so it works in the desktop app and Claude Code but not in claude.ai in a browser or on mobile. Those would need it hosted online, which would lose the visible browser and put your resume on a server.
- **What changed:** Registered in the desktop app's `claude_desktop_config.json` and at user level in `~/.claude.json` for Claude Code. The desktop app's config lives in `%LOCALAPPDATA%\Claude-Data\claude_pzs8sxrjxfjjc\`. Writing it to the Store app's `LocalCache` folder at first had no effect. The repo's `.mcp.json` already covers this folder.
- **Status:** In place.

### D18: Track every application, including ones made outside the tool
- **Why:** Stated as "Also want to track the applications I've applied to… To track for you."
- **What changed:**
  - `log_application` records an application made anywhere (LinkedIn, referrals, company sites, Workday). It reuses the stored job when company and title match, and otherwise stores a manual entry, which never appears in job rankings.
  - Every status change is kept with its date, source and evidence.
  - New tools: `application_history` and `application_summary` (counts, response rate, follow-ups).
  - `list_applications` now flags applications still "submitted" after 14 days with no news.
  - A new "assessment" status covers online assessments and coding challenges.
- **Status:** Built, with tests in `tests/test_tracking.py`.

### D19: Claude may read your email, but never edit it or write emails
- **Why:** Stated as "Claude is allowed to read not edit Or make emails."
- **What changed:** The `sync_applications_from_email` prompt and the server's instructions forbid sending, drafting, replying, forwarding, labelling, archiving and deleting. Only the company, role, status, email date and a "gmail:<id> | <subject>" reference are stored. Message bodies are never copied.
- **Status:** In place.

### D20: Apply status changes from email automatically
- **Why:** Stated as "Status changes from email be applied automatically."
- **What changed:** Email updates are applied without confirmation, with two guards:
  - They only move a status forward, so a late "thanks for applying" email can't undo "interviewing". Rejections and offers always apply.
  - Re-reading the same email records nothing new.

  You can still set any status yourself.
- **Status:** In place.

### D21: Back-fill applications from email since August
- **Why:** Stated as "Backfill should go since August."
- **What changed:** The email sync defaults to searching from 2026/08/01. You then asked for it to be run for you ("Just run them back from manually for me"). The run logged 36 applications: 18 submitted with no reply, 6 assessments or video interviews, and 12 rejected. A few emails that don't name a role were skipped, and two applications are recorded as "Unknown role" (Goldman Sachs, Citi).
- **Status:** Done.

### D22: Sync applications from email daily with a scheduled task in the desktop app
- **Why:** Not stated directly. You asked why the daily sync wasn't set up yet, then created it yourself as "daily sync" at 8:00 AM.
- **What changed:** A model can't start an MCP prompt by itself, so the sync instructions are also exposed as the `email_sync_instructions` tool (`36a35dd`). The task has to be a Claude Code task (Repository: `job-application-mcp`) with "Require this computer" on, so it can reach the local server and tracker.
- **Status:** In place on your side. The first run hasn't been checked yet.

### D23: Keep applying from the current watchlist
- **Why:** Stated as "let's continue applying."
- **What changed:** Ranking the watchlist against your real profile showed senior and overseas roles near the top, so the ranking was fixed:
  - A big experience gap now lowers a job's score sharply.
  - "Staff" and "chief" were added to your exclusions.
  - More countries are recognised in "Remote <country>".
  - "Dallas, TX" now matches a "texas" preference.
  - R was added to your profile skills, since it's on your resume.

  After the fixes, the Dallas Fed Research Analyst role is the only strong fit. It needs economics coursework and multivariable calculus, which you haven't confirmed yet.
- **Status:** Ranking fixes built and tested, not yet committed. The Dallas Fed application is waiting on your answers.

### D24: Move day-to-day work to the Claude desktop app
- **Why:** Stated as "I'm going to move this work onto the Claude desktop app."
- **Thinking:** The desktop app has the Gmail connection, the daily scheduled sync, and the visible browser for reviewing forms. It shares the same tracker and profile (`~/.job-mcp/`) as Claude Code.
- **Status:** In place.

### D25: Fix the problems found while applying from the desktop app
- **Why:** You pasted a list of problems from a desktop-app session, worst first, with a suggested fix for most of them. No other reasoning was stated.
- **Thinking:** Each item was fixed as follows (choices Claude made where the list didn't say how):
  - **Errors:**
    - Every tool now reports its real error message. The MCP library hides the text of any error that isn't a `ToolError`, which is why the Workday fill showed nothing.
  - **Workday:**
    - `fill_application` attaches the resume on the current wizard step, such as Autofill with Resume. It returns the step and a screenshot.
    - The user still completes the wizard. This doesn't settle the open question about automatic Workday filling.
  - **Discovery:**
    - `discover_jobs` runs in the background and saves each board as it finishes.
    - It answers within about 25 seconds. `discovery_status` shows progress after that.
    - Workday and Remotive search every desired title. Workday is capped at 8 requests per board to stay under its rate limit.
  - **Cover letters:**
    - `cover_letter_path` attaches your own file.
    - Generated letters are named after the resume, for example `JoshuaN_CoverLetter_<Company>.docx`.
    - Cover letter fields are no longer listed as auto-filled. Without a letter they're reported as skipped.
  - **Tracking:**
    - `applied_on` is set only once an application is submitted (or a later status arrives).
    - It uses your local date rather than UTC.
  - **Ranking:**
    - The experience check reads the whole posting, not just the first 4,000 characters, and understands en dashes.
    - It takes the largest required figure and ignores "preferred" ones.
    - It adds a note even when you're within a year of the requirement.
    - The text score is no longer 0.0 for single postings: it now uses all stored postings for word weights.
  - **Profile:**
    - The resume's graduation date (Spring 2027, stored as 2027-05) is in the profile.
    - Postings with a graduation window get a note, and are scored down by half if 2027 is outside it.
  - **Locations:**
    - Major cities listed without a state ("Austin") now match a state preference.
    - Location preferences match whole words.
  - **Form filling:**
    - An exact city ("Houston, Texas") beats a longer one ("South Houston").
    - The screenshot comes back as an image.
  - **Ranking output:**
    - `rank_jobs` returns compact rows above 20 results.
    - It takes `offset`, `title_contains` and `company`.
- **Status:** Built and tested (64 tests), not yet committed.

---

## Open questions

Not yet decided. Each needs your call.

- **Dallas Fed Research Analyst:** have you taken economics coursework and multivariable calculus?
- **Watchlist:** add employers that hire new grads (investment offices, energy trading, bank analyst programs, tech and data in Texas)? Which focus?
- **Unknown roles:** which Goldman Sachs and Citi roles were the back-filled applications for?

- **Automatic Workday filling:** build it against a real Workday account you create (submission off), or keep Workday assisted?
- **Old branch:** delete `workday-resume-versions-fixes`, now that it's merged into `main`?
- **Choices Claude made on your behalf during testing, awaiting confirmation:**
  - Target titles.
  - Target locations.
  - Answering "No" to SMS and WhatsApp consent.
- **Outdated tailored resume:** `Palantir_FDE_JoshuaN_Resume (4).pdf` still lists an ended internship as "Present". Update it before sending it anywhere.
