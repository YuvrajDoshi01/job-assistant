# Summer 2027 job assistant

Requires Python 3.11+ on Linux or macOS. Install with `python -m pip install -r requirements.txt` and `python -m playwright install chromium`.

1. The default sources are the [SimplifyJobs Summer 2027 internship feed](https://github.com/SimplifyJobs/Summer2027-Internships) and the [StoreSignal ATS directory](https://github.com/storesignalhq/ats-job-boards). Greenhouse boards are divided into four balanced batches. Full scans run every 7–8 minutes (`:02/:32` batch 1, `:10/:40` batch 2, `:17/:47` batch 3, `:25/:55` batch 4 UTC) to cover the full directory every 30 minutes when boards respond within the scan budget. Each full scan also rotates through up to eight Ashby, four Lever, and four SmartRecruiters boards. Add sources to `config/feeds.json` or supplement the defaults with `JOB_ASSISTANT_FEEDS_JSON`. ATS entries use `type` (greenhouse, lever, ashby, or smartrecruiters), `board`, and `company`. RSS entries use `type: rss` and `url`, with optional company and location defaults. Curated entries use `type: curated` and a JSON URL serving an array of title, company, location, apply_url, and optional description objects. A source dedicated to the season can set `season: Summer 2027`. Set `us_remote: true` only for a source whose unspecified remote locations are restricted to the US.
2. Put your resume in `resume/base_resume.local.md` or set `GOOGLE_DOC_ID` and supply either `GOOGLE_SERVICE_ACCOUNT_JSON` / `GOOGLE_APPLICATION_CREDENTIALS` or `GOOGLE_OAUTH_TOKEN_JSON` / `GOOGLE_OAUTH_TOKEN_FILE`. Grant the credential access to the document and enable the Drive API. Run `python src/sync_docs.py` for a standalone Markdown pull. Its default destination is `resume/base_resume.md`, so review changes before committing. Actions can use the `LOCAL_BASE_RESUME` secret as a fallback. An optional `resume/quant_resume.local.md` (or the `QUANT_BASE_RESUME` secret) supplies the base for quant and quant-adjacent roles.
3. Add reviewed replacements in `data/master_facts.local.json` or `MASTER_FACTS_JSON`. Each item in `resume_bullets` has an `id`, a verbatim original bullet body under `replaces`, and a verbatim approved alternative for the same entry under `text`. Put the exported skill in `skills/resume_tailor_skill.local.md` or `RESUME_TAILOR_SKILL`. Without an OpenAI key or usable JD sections, the base resume is used as-is.
4. Add `config/profile.local.json` or `JOB_PROFILE_JSON` with `fields` mapping profile keys to strings and `portals` keyed by HTTPS hostname. Each portal entry has a `form` CSS selector, a `resume` file-input selector, and `fields` mapping profile keys to form-relative selectors. Use ISO dates for keys ending in `_date` and yes/no for `work_authorized_us`, `requires_sponsorship_now`, and `requires_sponsorship_future`. Unknown questions are left for manual review.

Run `DRY_RUN_SUBMIT=true python src/orchestrator.py`. Use `--ingest-only` for an eligibility count, `--links-only` to save all new matching application links without loading a resume, or `--no-sync` for a local resume. Set `NOTIFY_WEBHOOK_URL` to an HTTPS endpoint that accepts the JSON summary. No posting is submitted. Playwright fills the offline copy of a mapped HTML form and saves a screenshot with the application URL in draft metadata. Portals requiring JavaScript, login, redirects, or intermediate steps are handled manually. Review the generated PDF and re-enter or upload the draft in the live portal.

Actions runs a full Greenhouse batch scan every 7–8 minutes (covering all four batches every 30 minutes) and supports manual dispatch (`full` or `quick`). Open the run summary for clickable application URLs and download `matched-jobs` for the full list. The workflow uses links-only mode when no resume secrets or Google Doc are configured. Resume and screenshot artifacts are uploaded on private repositories only. Configure repository variables and secrets using the names in the workflow. Deduplication uses local JSON or the Actions cache. If the cache is evicted, listings can reappear. To retry a manually skipped listing after configuring its portal, remove its hash entry from local state or reset the Actions cache.

Run the fixture suite with `PYTHONPATH=src python -m unittest discover -s tests -v` after installing Chromium.

On the private repository, the workflow updates the [GitHub job tracker](https://github.com/YuvrajDoshi01/job-assistant/blob/job-tracker/JOB_TRACKER.md). Edit that file on the `job-tracker` branch and change a job’s checkbox from `[ ]` to `[x]` when you apply. Keep the row in place for future deduplication.

For a local record of manual applications, download the `matched-jobs`
artifact from an Actions run and import it locally:

```sh
python src/job_tracker.py ~/Downloads/matched-jobs.zip
```

The importer also accepts extracted `matched-jobs.json` files and multiple
reports in one command. In `JOB_TRACKER.local.md`, change a job's checkbox from
`[ ]` to `[x]` after applying. Keep checked rows in the file so future imports
retain their status. The checklist is excluded from Git.

The Actions summary and tracker sort by the source-reported posting date, newest first. Listings with no posting date are shown last.

On the private repository, discovery compares each scan with the GitHub tracker and only reports previously untracked jobs posted after the initial tracker’s newest posting timestamp (December 23, 2026 at 16:08:16 UTC). The cutoff stays fixed so boards visited later in the rotation can still contribute qualifying listings. Listings without a posting timestamp are excluded from these incremental updates.

## Always-on fallback scheduler

The Worker in `scheduler/` checks GitHub 3 minutes after each slot (`:05, :13, :20, :28, :35, :43, :50, :58` UTC).
It dispatches the same workflow when no run has been recorded for that
slot, using the same full scan mode and Greenhouse batch. Dispatches appear as `workflow_dispatch` in GitHub Actions.

Create a fine-grained GitHub token limited to `job-assistant` with **Actions:
Read and write**. Use a terminal signed in to Cloudflare and, from the project
root, run:

```sh
cd scheduler
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_WORKFLOW_TOKEN
```

Paste the token only when Wrangler prompts for the secret. Check the Worker's
Cron Events or Logs and GitHub Actions after the next slot.

## Google Sheets

To mirror jobs into Google Sheets, enable the Google Sheets API for a Google
Cloud service account and share your spreadsheet with the service account's
email as an Editor. Use a tab named `Jobs` with the header
`Posted, Company, Role, Location, Apply URL, Status, Notes` in cells A1:G1,
or leave that tab blank for the sync to add the header. In the private GitHub
repository's Actions settings, add `JOB_SHEET_ID` as a repository variable
and the service-account JSON as the `GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON`
repository secret. The spreadsheet ID is between `/d/` and `/edit` in the URL.

Each workflow run syncs the tracker after its update and inserts new jobs directly below the header. Existing URLs are skipped,
including on retries. Edit Status and Notes directly in the sheet. The sync keeps
existing rows intact and uses the GitHub checkbox only for a newly imported row.

The tracker also accepts US Fall 2027 software engineering and quantitative research co-ops. These use the existing tracker and Google Sheets Jobs tab. Active, dated Fall co-ops can be added on first discovery even if their posting date predates the Summer tracker cutoff.

Scheduled and manually dispatched Actions scans use the original publication timestamp to keep only postings from today in America/New_York. This applies across all configured sources. Future timestamps are skipped. Eligible jobs with a date are sorted newest first. Jobs without a date can be added with a blank Posted cell if their normalized application link is new. Existing tracker rows stay in place.

## RippleMatch and Wellfound alerts

The rotating employer directory also scans Ashby, Lever, and SmartRecruiters
boards. SmartRecruiters scans the first 100 U.S. postings on each selected
board and loads up to four relevant posting descriptions per visit.

Use [RippleMatch Job Matches](https://resources.ripplematch.com/i-signed-up-for-ripplematch-a-few-months-ago-and-no-one-has-reached-out-to-me.-why-not-ripplematch-help-center)
and [Wellfound saved-search alerts](https://help.wellfound.com/article/782-saved-searches)
for opportunities that appear only on those platforms. To bring alert links
into the same tracker, select **Actions → Job assistant → Run workflow** and
paste up to 20 entries in `job_board_alerts` as a JSON array. For example:

```json
[{"title":"Summer 2027 Software Engineering Intern","company":"Example","location":"Boston, MA","apply_url":"https://wellfound.com/jobs/1234-example"}]
```

Use the public job link and the title and location exactly as listed. Include
`description` when the title doesn't identify the season or area and
`posted_at` if the alert provides a posting date. Imports follow the existing
role, location, date, and duplicate rules. The workflow treats links as data
and does not fetch the RippleMatch or Wellfound page during this import.

The Greenhouse batch runs with up to 12 workers and starts at most 15 requests per second, including retries. Set the GitHub Actions variable `GREENHOUSE_REQUESTS_PER_SECOND` to a lower cap if needed. HTTP 429 pauses requests across all Greenhouse workers and caps the rest of that run at six requests per second. The Actions summary reports successful, unavailable, failed, and deferred boards for each batch.

On hourly quick runs, Sheets sync starts only after new jobs reach the tracker. Full runs also reconcile the sheet, and manual runs can request `sync_sheet` to retry a write. To see faster alerts for an employer, configure its board directly rather than relying only on the rotating directory. Check GitHub’s billed job time after rollout since runner usage depends on actual durations and updates.
