# Job Application MCP

An MCP server that takes a resume and works through the rest of a job application:

```
resume ─► profile ─► discover jobs ─► rank by relevance ─► tailor ─► fill form ─► you approve ─► track
```

The MCP client's model (Claude, for example) handles the judgment calls: confirming preferences, picking jobs, writing cover letters and answering custom questions. The server handles the mechanics: parsing, fetching, scoring, browser automation and tracking.

## Design choices

| Concern | Approach | Why |
|---|---|---|
| Job sources | Public **Greenhouse, Lever, Ashby and Workday** job-board APIs for a company watchlist, plus **Remotive** for remote roles | No API keys needed, and these are the ATSes most tech companies use. LinkedIn and Indeed prohibit scraping and automated applying, so they aren't sources. |
| Relevance | Local score: TF-IDF similarity (40%), skill coverage (30%), title match (20%), location fit (10%), with a seniority-fit penalty | Free and fast, and every score comes with an explanation (matched and missing skills). The LLM then reads the top postings in full. |
| Applying | Playwright fills the ATS's own hosted form in a **visible** browser | ATS submission APIs need the *employer's* key, so filling the hosted form is the only general route. |
| Safety | `submit=false` by default. The tool instructions forbid submitting without explicit approval, and the server won't submit while required fields are empty. | It's your name on the application, and CAPTCHAs and odd custom widgets need a human anyway. |

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

### Connect to Claude Code

A `.mcp.json` in this folder already registers the server, so opening Claude Code here picks it up. To add it somewhere else:

```bash
claude mcp add job-application -- "/path/to/job-application-mcp/.venv/Scripts/job-application-mcp.exe"
```

### Connect to Claude Desktop

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "job-application": {
      "command": "/path/to/job-application-mcp/.venv/Scripts/job-application-mcp.exe"
    }
  }
}
```

## Usage

Run the built-in prompt **`apply_to_best_jobs`** with your resume path, or just say:

> Here's my resume at C:\Users\me\resume.pdf. Find the most relevant backend roles at Stripe, Ramp, Anthropic, Palantir, Figma and Datadog and help me apply to the top 5.

### Tools

| Tool | Purpose |
|---|---|
| `load_resume(path)` | Parse a .pdf, .docx, .txt or .md resume into a profile (contact details, skills, titles, years of experience, graduation date) |
| `find_resumes(folder?)` | List resume versions on disk, newest first, so each application can attach the best fit |
| `get_profile` / `update_profile` | Review the profile and set preferences: `desired_titles`, `desired_locations`, `remote_ok`, `exclude_keywords`, `work_authorization`, … |
| `find_company_boards(companies)` | Find each company's Greenhouse, Lever or Ashby board slug |
| `add_companies` / `remove_companies` / `list_companies` | Manage the watchlist. For Workday, pass the career-site URL, e.g. `https://salesforce.wd12.myworkdayjobs.com/External_Career_Site` |
| `discover_jobs` / `discovery_status` | Fetch every watched board (plus Remotive) and mark closed postings inactive. Runs in the background and saves each board as it finishes; `discovery_status` shows progress |
| `rank_jobs(...)` | Scored list with explanations, including experience asked for versus yours and graduation windows. Filters: `remote_only`, `location_strict`, `applyable_only`, `min_score`, `title_contains`, `company`. Paging: `offset`; `compact` rows (the default above 20 results) |
| `get_job(job_id)` | Full posting plus match analysis, for tailoring a cover letter |
| `open_application(job_id, resume_path?)` | Open the form in a browser and return `auto_filled` and `needs_answers` fields. Workday jobs open for you to complete (see below) |
| `fill_application(job_id, answers, cover_letter, submit=False, resume_path?, cover_letter_path?)` | Fill the form, attach the resume (or the chosen version) and the cover letter (your own file, or text saved as `<Name>_CoverLetter_<Company>.docx`), and return a screenshot of the form |
| `update_application` / `list_applications` | Track status: drafted → filled → submitted → interviewing / rejected / offer |

`fill_application` reports the value actually chosen for each dropdown. When a fuzzy match picked something other than what was asked for, it includes `requested`. For example, asking for "State University" might return "Adams State University", which should be confirmed with you.

## Data

Everything is stored locally in `~/.job-mcp/`, or in `JOB_MCP_HOME` if set: the SQLite database, a copy of your resume, generated cover letters, form screenshots and a persistent browser profile. Set `JOB_MCP_HEADLESS=1` to run the browser headless, for tests only.

## Known limitations

- Form filling is heuristic. The standard fields (name, email, phone, resume, LinkedIn, GitHub, location) and most dropdowns, radios and checkboxes work on all three ATSes. Some widgets still need a manual touch, such as Google-Places location pickers.
- Lever and some Greenhouse boards use hCaptcha or reCAPTCHA on submit. Solve it in the open browser.
- Workday is **assisted**, not automatic. Each company needs its own Workday account, which you create or sign in to yourself (the server never handles passwords), and the application is a multi-page wizard. `fill_application` attaches your resume on the Autofill with Resume step and returns a screenshot; the model drafts your answers for each page. Workday also allows only about 5 requests a minute, so discovery is throttled (about 2 minutes per Workday board, several at once), searches every target title (at most 8 requests per board), and downloads a posting's description only when `get_job` opens it. Until then `rank_jobs` marks it `details_pending` and scores it on title and location alone.
- Remotive jobs link to arbitrary sites. Apply to those manually, then call `update_application(status="submitted")`.
- Resume parsing is heuristic. The LLM sees the raw text and corrects the profile through `update_profile`.

## Tests

```bash
pytest
```
