import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import form_fill
import ingest
import job_tracker
import notify
import orchestrator
import sync_docs
import sync_sheets
from tailor import Tailor, apply_patch, render_pdf
from verify import check_inputs, verify

BASE = "# Sample Candidate\n- Built a Python tool\n- Analyzed a dataset\n"
FACTS = {"resume_bullets": [{"id": "python", "replaces": "Built a Python tool",
                            "text": "Built a command-line tool in Python"}]}
VALID_PATCH = {"operations": [
    {"op": "replace", "line": 2, "fact_id": "python", "text": "Built a command-line tool in Python"},
    {"op": "reorder", "start": 2, "order": [3, 2]},
]}
PROFILE = {"fields": {"first_name": "Sample"}, "portals": {"example.test": {
    "form": "form", "resume": "#resume", "fields": {"first_name": "#first"},
}}}
JD = "<nav>Menu</nav><h2>Requirements</h2><p>Python</p><h2>Benefits</h2><p>Extras</p>"
URL = "https://example.test/apply"


def sample():
    return ingest.make_job("Summer 2027 Software Engineering Intern", "Example",
                           "Boston, MA", URL, JD)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        browser_env = {key: os.environ[key] for key in ("PLAYWRIGHT_BROWSERS_PATH", "PATH", "HOME")
                       if key in os.environ}
        env = patch.dict(os.environ, {**browser_env, "DRY_RUN_SUBMIT": "true",
                                     "OPENAI_API_KEY": "test"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_filter_clean_and_dedup(self):
        job = sample()
        self.assertEqual(job.description, "Python")
        self.assertEqual(ingest.canonical_url(URL + "/?utm_term=ad"), URL)
        self.assertIsNone(ingest.make_job(job.title, job.company, "London, UK", URL, JD))
        self.assertIsNone(ingest.make_job("Summer 2026 Quant Developer Intern", job.company,
                                         job.location, URL, JD))
        self.assertIsNone(ingest.make_job("Summer 2027 Sales Intern", job.company, job.location, URL, JD))
        records = [(job.title, job.company, job.location, URL + "?utm_source=a", JD)] * 3
        with patch.object(ingest, "records", return_value=records):
            selected, errors = ingest.ingest([{}], {}, 5)
            self.assertEqual((selected, errors), ([job], 0))
            selected, errors = ingest.ingest(
                [{}], {job.job_hash: {"url_hash": job.url_hash, "status": "draft_ready"}}, 5
            )
            self.assertEqual((selected, errors), ([], 0))

    def test_feed_adapters(self):
        fixtures = [
            ({"type": "greenhouse", "board": "example", "company": "Example"},
             {"jobs": [{"title": "Intern", "location": {"name": "NYC"},
                        "absolute_url": URL, "content": JD}]}),
            ({"type": "lever", "board": "example", "company": "Example"},
             [{"text": "Intern", "categories": {"location": "NYC"}, "applyUrl": URL}]),
            ({"type": "ashby", "board": "example", "company": "Example"},
             {"jobs": [{"title": "Intern", "location": "NYC", "applyUrl": URL}]}),
            ({"type": "curated", "url": URL},
             [{"title": "Intern", "location": "NYC", "company": "Example", "apply_url": URL}]),
        ]
        for feed, payload in fixtures:
            with self.subTest(feed=feed["type"]), patch.object(ingest.requests, "get") as get:
                get.return_value.json.return_value = payload
                self.assertEqual(list(ingest.records(feed))[0][:4], ("Intern", "Example", "NYC", URL))
        with patch.object(ingest.requests, "get") as get:
            get.return_value.content = (
                b"<rss><channel><item><title>Intern</title><link>https://example.test/apply</link>"
                b"</item></channel></rss>"
            )
            feed = {"type": "rss", "url": URL, "company": "Example", "location": "NYC"}
            self.assertEqual(list(ingest.records(feed))[0][:4], ("Intern", "Example", "NYC", URL))

    def test_lever_uses_creation_date_then_publication_date(self):
        feed = {"type": "lever", "board": "Example", "company": "Example"}
        entry = {"text": "Software Engineering Intern (Summer 2027)",
                 "categories": {"location": "Boston, MA"}, "applyUrl": URL}
        with patch.object(ingest, "fetch_feed") as fetch:
            fetch.return_value.json.return_value = [
                {**entry, "createdAt": 1790650275686, "publishedAt": "2026-12-29"},
                {**entry, "createdAt": "", "publishedAt": "2026-12-29"},
                entry,
            ]
            self.assertEqual(
                [record[5] for record in ingest.records(feed)],
                ["2026-09-29T02:51:15+00:00", "2026-12-29T00:00:00+00:00", None],
            )

    def test_scan_always_includes_directories(self):
        fast = {"type": "simplify", "url": URL}
        pinned = {"type": "greenhouse", "board": "pinned", "company": "Pinned"}
        directory = {"type": "ats_directory", "url": URL}
        args = argparse.Namespace(ingest_only=True, no_sync=True, links_only=False)
        with patch.object(orchestrator, "input_json", return_value=[fast, directory, pinned]), \
                patch.object(orchestrator, "ingest", return_value=([], 0)) as ingest_jobs, \
                patch.dict(os.environ, {"JOB_SCAN_MODE": "quick"}):
            orchestrator.run(args, self.directory / "state.json")
        self.assertEqual(ingest_jobs.call_args.args[0], [fast, directory, pinned])

    def test_explicit_greenhouse_batch_keeps_other_ats_rotating(self):
        csv_data = "ats,slug,company_name\n" + "\n".join(
            f"{kind},{kind}{i:02},Company {i}" for kind in ("greenhouse", "ashby") for i in range(10)
        )
        first = list(ingest.directory_boards(csv_data, 1, {"ashby": 2}, greenhouse_shards=4,
                                            greenhouse_batch_number=3))
        second = list(ingest.directory_boards(csv_data, 2, {"ashby": 2}, greenhouse_shards=4,
                                             greenhouse_batch_number=3))
        self.assertNotEqual(first[:2], second[:2])
        self.assertEqual(first[2:], second[2:])
        self.assertEqual([item["board"] for item in first[2:]], ["greenhouse02", "greenhouse06"])

    def test_board_directory_rotates_and_deduplicates(self):
        csv_data = "ats,slug,company_name\n" + "\n".join(
            f"greenhouse,board{i:02},Company {i}" for i in range(66)
        )
        csv_data += "\ngreenhouse,board00,Company 0\nlever,other,Other\n"
        first = list(ingest.directory_boards(csv_data, 1, {"greenhouse": 64}))
        second = list(ingest.directory_boards(csv_data, 2, {"greenhouse": 64}))
        self.assertEqual(len(first), 64)
        self.assertEqual([item["board"] for item in second[:3]], ["board64", "board65", "board00"])
        self.assertEqual(len({item["board"] for item in first + second}), 66)

    def test_four_greenhouse_batches_cover_the_directory_once(self):
        rows = "ats,slug,company_name\n" + "\n".join(
            f"greenhouse,firm{i:04d},Firm {i}" for i in range(5591)
        )
        batches = [list(ingest.directory_boards(rows, number, {}, greenhouse_shards=4))
                   for number in range(1, 6)]
        self.assertEqual([len(batch) for batch in batches[:4]], [1398, 1398, 1398, 1397])
        board_ids = [board["board"] for batch in batches[:4] for board in batch]
        self.assertEqual(len(set(board_ids)), 5591)
        self.assertEqual(batches[0], batches[4])

    def test_greenhouse_rate_limit_pauses_all_workers(self):
        with patch.object(ingest.time, "monotonic", return_value=100):
            pace = ingest.GreenhousePacer(deadline=300)
            pace.reserve()
            self.assertAlmostEqual(pace.next_request, 100 + 1 / ingest.GREENHOUSE_REQUESTS_PER_SECOND)
            pace.backoff(25)
            self.assertEqual(pace.next_request, 125)
            self.assertEqual(pace.requests_per_second, 6)
            self.assertEqual(pace.rate_limits, 1)
            pace.backoff(120)
            with self.assertRaises(ingest.GreenhouseDeferred):
                pace.reserve()

    def test_greenhouse_batch_reports_unavailable_and_deferred(self):
        directory = SimpleNamespace(
            text="ats,slug,company_name\n" + "\n".join(
                f"greenhouse,firm{i},Firm {i}" for i in range(9)
            )
        )

        def scan(source, *args, **kwargs):
            outcome = {"firm0": "succeeded", "firm4": "unavailable", "firm8": "deferred"}
            return [], 0, outcome[source["board"]]

        with patch.object(ingest, "fetch_feed", return_value=directory), \
                patch.object(ingest, "scan_source", side_effect=scan), \
                patch.dict(os.environ, {"GITHUB_RUN_NUMBER": "1"}):
            diagnostics = {}
            jobs, errors = ingest.ingest([{"type": "ats_directory", "url": URL}], {}, None,
                                         diagnostics=diagnostics)
        self.assertEqual((jobs, errors), ([], 0))
        self.assertEqual(diagnostics["greenhouse_batch"], {
            "number": 1, "total_batches": 4, "scheduled": 3, "succeeded": 1,
            "unavailable": 1, "failed": 0, "deferred": 1,
            "rate_limits": 0, "final_requests_per_second": 15,
        })

    def test_ats_rotation_and_board_alerts_use_the_existing_filters(self):
        csv_data = ("ats,slug,company_name\nashby,Startup,Startup\nlever,Example,Example\n"
                    "smartrecruiters,BoschGroup,Bosch\nother,skip,Skip\n")
        boards = list(ingest.directory_boards(csv_data, 1, ingest.DIRECTORY_BATCHES, greenhouse_shards=4))
        self.assertEqual([(board["type"], board["board"]) for board in boards],
                         [("ashby", "Startup"), ("lever", "Example"),
                          ("smartrecruiters", "BoschGroup")])
        base = {"title": "Software Engineering Intern (Summer 2027)",
                "company": "Example", "location": "Boston, MA"}
        alerts = [{**base, "apply_url": "https://app.ripplematch.com/v2/public/job/abc123?ref=mail"},
                  {**base, "apply_url": "https://www.wellfound.com/jobs/1234-intern?tracking=mail"},
                  {**base, "title": "Software Engineering Intern (Summer 2026)",
                   "apply_url": "https://wellfound.com/jobs/5678-intern"}]
        jobs, errors = ingest.ingest([{"type": "board_alerts", "listings": alerts}], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual({job.url for job in jobs}, {
            "https://app.ripplematch.com/v2/public/job/abc123",
            "https://wellfound.com/jobs/1234-intern",
        })

    def test_smartrecruiters_checks_posting_details_before_adding_jobs(self):
        feed = {"type": "smartrecruiters", "company": "Example", "board": "Example"}
        listing = {"id": "123", "name": "Software Engineering Intern",
                   "location": {"city": "Pittsburgh", "region": "PA", "country": "us"},
                   "releasedDate": "2026-12-23"}
        detail = {"applyUrl": "https://jobs.smartrecruiters.com/Example/123-intern",
                  "jobAd": {"sections": {"jobDescription": {"text": "Program runs in Summer 2027"},
                                        "qualifications": {"text": "Experience with Python"}}}}
        with patch.object(ingest, "fetch_feed") as fetch:
            fetch.side_effect = [SimpleNamespace(json=lambda: {"content": [listing]}),
                                 SimpleNamespace(json=lambda: detail)]
            jobs, errors = ingest.ingest([feed], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual(len(jobs), 1)
        self.assertIn("Experience with Python", jobs[0].description)
        self.assertTrue(fetch.call_args.args[0].endswith("/postings/123"))

    def test_curated_feed_uses_only_active_target_season(self):
        item = {"title": "Software Engineer Intern", "company_name": "Example",
                "locations": ["NYC", "London, UK"], "url": URL, "is_visible": True,
                "active": True, "terms": ["Summer 2027"]}
        with patch.object(ingest.requests, "get") as get:
            get.return_value.json.return_value = [
                item, {**item, "active": False}, {**item, "terms": ["Summer 2026"]},
            ]
            jobs, errors = ingest.ingest([{"type": "simplify", "season": "Summer 2027",
                                           "url": URL}], {}, None)
        self.assertEqual((len(jobs), errors), (1, 0))
        self.assertEqual(jobs[0].url, URL)

    def test_links_only_reports_all_matches_and_remembers_them(self):
        fixture = [(f"Summer 2027 Software Engineering Intern {i}", f"Example {i}",
                    "Boston, MA", URL + f"/{i}", JD) for i in range(7)]
        summary_file = self.directory / "summary.md"
        state = self.directory / "state.json"
        args = argparse.Namespace(ingest_only=False, no_sync=True, links_only=True)
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "input_json", return_value=[{}]), \
                patch.object(ingest, "records", return_value=fixture), \
                patch.object(orchestrator, "Tailor") as factory, \
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}):
            result = orchestrator.run(args, state)
            repeat = orchestrator.run(args, state)
        factory.assert_not_called()
        self.assertEqual((result["matched"], result["llm_calls"], repeat["matched"]), (7, 0, 0))
        self.assertEqual(summary_file.read_text().count("[Open application]"), 7)
        report = json.loads((self.directory / "artifacts/matched-jobs.json").read_text())
        self.assertEqual(len(report), 7)

    def test_tracker_keeps_applied_links_and_imports_actions_zip(self):
        from zipfile import ZipFile

        path = self.directory / "matched-jobs.zip"
        listing = {"company": "Example", "title": "Software Engineer Intern",
                   "location": "Boston, MA", "url": URL + "?utm_source=one"}
        with ZipFile(path, "w") as archive:
            archive.writestr("matched-jobs.json", json.dumps([listing]))
        first, added = job_tracker.merge("", job_tracker.load_listings(path))
        self.assertEqual(added, 1)
        applied = first.replace("- [ ] ", "- [x] ", 1)
        same = {**listing, "url": URL + "?utm_source=two"}
        different = {**listing, "title": "Quant Intern", "url": URL + "/quant"}
        refreshed, added = job_tracker.merge(applied, [same, different, different])
        self.assertEqual(added, 1)
        self.assertEqual(refreshed.count("- [x] "), 1)
        self.assertEqual(refreshed.count("- [ ] "), 1)
        self.assertIn("[Apply](" + URL + ")", refreshed)

    def test_listing_order_uses_posted_date_with_undated_last(self):
        records = [
            ("Summer 2027 Software Intern", "Aardvark", "Boston, MA", URL + "/a", JD, "2026-04-01"),
            ("Summer 2027 Software Engineer Intern", "Zebra", "Boston, MA", URL + "/z", JD, "2026-05-01"),
            ("Summer 2027 Quant Research Intern", "Beta", "Boston, MA", URL + "/b", JD, None),
        ]
        records[0] = (records[0][0].replace("Software Intern", "Software Engineer Intern"),
                      *records[0][1:])
        with patch.object(ingest, "records", return_value=records):
            jobs, errors = ingest.ingest([{}], {}, None)
        self.assertEqual([job.company for job in jobs], ["Zebra", "Aardvark", "Beta"])
        self.assertEqual(errors, 0)
        rows = [{"company": job.company, "title": job.title, "location": job.location,
                 "url": job.url, "posted_at": job.posted_at} for job in reversed(jobs)]
        tracker, _ = job_tracker.merge("", rows[:2])
        tracker, _ = job_tracker.merge(tracker.replace("- [ ] ", "- [x] ", 1), rows[2:])
        self.assertLess(tracker.index("Zebra"), tracker.index("Aardvark"))
        self.assertLess(tracker.index("Aardvark"), tracker.index("Beta"))
        self.assertIn("- [x] 2026-04-01", tracker)

    def test_incremental_tracker_keeps_unseen_undated_jobs_and_excludes_stale_jobs(self):
        def job(company, date):
            return ingest.make_job("Summer 2027 Software Engineer Intern", company,
                                   "Boston, MA", URL + "/" + company, JD, date)

        known = job("Known", "2027-01-12")
        recent = job("New", "2027-01-11")
        listing = {"company": known.company, "title": known.title,
                   "location": known.location, "url": known.url}
        tracker, _ = job_tracker.merge("", [listing])
        snapshot = self.directory / "JOB_TRACKER.md"
        snapshot.write_text(tracker)
        args = argparse.Namespace(ingest_only=False, no_sync=True, links_only=True)
        candidates = [known, recent, job("Equal", "2027-01-10"),
                      job("Old", "2027-01-09"), job("Undated", None)]
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "input_json", return_value=[]), \
                patch.object(orchestrator, "ingest", return_value=(candidates, 0)), \
                patch.dict(os.environ, {"JOB_TRACKER_ENABLED": "true",
                                        "JOB_TRACKER_PATH": str(snapshot),
                                        "JOB_TRACKER_SINCE": "2027-01-10"}):
            output = orchestrator.run(args, self.directory / "state.json")
        self.assertEqual(output["matched"], 2)
        self.assertEqual(output["listings"][0]["url"], recent.url)
        inbox = json.loads((self.directory / "artifacts/tracker-input.json").read_text())
        self.assertEqual([row["url"] for row in inbox], [recent.url, URL + "/Undated"])

    def test_sheets_inserts_new_jobs_at_the_top_and_preserves_edits(self):
        from unittest.mock import Mock

        listing = {"company": "Example", "title": "Software Engineer Intern",
                   "location": "Boston, MA", "url": URL, "posted_at": "2027-01-01"}
        second = {**listing, "url": URL + "/quant", "title": "Quant Research Intern"}
        markdown, _ = job_tracker.merge("", [listing, second])
        markdown = markdown.replace("- [ ] ", "- [x] ", 1)
        rows = sync_sheets.tracker_rows(markdown)
        self.assertEqual(rows[0][5], "Applied")
        existing = [*rows[0][:5], "Interviewing", "Keep this note"]
        session = Mock()
        current = Mock()
        current.json.return_value = {"values": [sync_sheets.HEADERS, existing]}
        metadata = Mock()
        metadata.json.return_value = {"sheets": [{"properties": {"sheetId": 17, "title": "Jobs"}}]}
        session.get.side_effect = [current, metadata]
        self.assertEqual(sync_sheets.sync_missing(session, "sheet_test", rows), 1)
        insert, update = session.post.call_args.kwargs["json"]["requests"]
        self.assertEqual(insert["insertDimension"]["range"],
                         {"sheetId": 17, "dimension": "ROWS", "startIndex": 1, "endIndex": 2})
        self.assertEqual(update["updateCells"]["start"]["rowIndex"], 1)
        values = update["updateCells"]["rows"][0]["values"]
        self.assertEqual([cell["userEnteredValue"]["stringValue"] for cell in values], rows[1])

        session.reset_mock(side_effect=True)
        session.get.return_value.json.return_value = {"values": [sync_sheets.HEADERS, existing, rows[1]]}
        self.assertEqual(sync_sheets.sync_missing(session, "sheet_test", rows), 0)
        session.post.assert_not_called()

    def test_fall_2027_interns_and_quant_roles_reach_the_existing_sheet(self):
        feed = {"type": "simplify", "seasons": ["Summer 2027", "Fall 2027"], "url": URL}
        listing = {"title": "Software Engineering Co-op", "company_name": "Example",
                   "locations": ["Boston, MA"], "url": URL, "is_visible": True,
                   "active": True, "terms": ["Fall 2027"], "date_posted": 1797638400}
        with patch.object(ingest.requests, "get") as get:
            get.return_value.json.return_value = [
                listing,
                {**listing, "title": "Software Engineer Intern", "url": URL + "/intern"},
                {**listing, "title": "Quant Developer Co-op", "url": URL + "/quant-dev"},
                {**listing, "title": "Systematic Trading Intern", "url": URL + "/trading"},
            ]
            jobs, errors = ingest.ingest([feed], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual(
            {job.title for job in jobs},
            {
                "Software Engineering Co-op (Fall 2027)",
                "Software Engineer Intern (Fall 2027)",
                "Quant Developer Co-op (Fall 2027)",
                "Systematic Trading Intern (Fall 2027)",
            },
        )
        self.assertEqual(len(job_tracker.select_untracked(jobs, "", "2026-12-23")), 4)
        rows = [{"company": job.company, "title": job.title, "location": job.location,
                 "url": job.url, "posted_at": job.posted_at} for job in jobs]
        tracker, _ = job_tracker.merge("", rows)
        self.assertEqual({row[2] for row in sync_sheets.tracker_rows(tracker)}, {job.title for job in jobs})
        self.assertEqual(job_tracker.select_untracked(jobs, tracker, "2026-12-23"), [])

        quant = ingest.make_job("2027 Autumn Quantitative Research Co‑op", "Quant Firm",
                                "New York, NY", URL + "/quant", "")
        self.assertIsNotNone(quant)
        self.assertTrue(quant.is_quant)
        self.assertIsNone(ingest.make_job("Fall 2026 Software Engineering Co-op", "Example",
                                         "Boston, MA", URL, "Similar to our Fall 2027 program"))

    def test_grounding_and_pdf(self):
        markdown = apply_patch(BASE, VALID_PATCH, FACTS)
        self.assertTrue(markdown.endswith("- Analyzed a dataset\n- Built a command-line tool in Python\n"))
        invented = {"operations": [
            {"op": "replace", "line": 2, "fact_id": "python", "text": "Led a team of 100"},
        ]}
        with self.assertRaises(ValueError):
            apply_patch(BASE, invented, FACTS)
        render_pdf(markdown, self.directory / "resume.pdf")
        self.assertTrue((self.directory / "resume.pdf").read_bytes().startswith(b"%PDF-"))

    def test_zero_new_jobs_and_call_cap(self):
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        with patch.object(orchestrator, "ingest", return_value=([], 0)), \
                patch.object(orchestrator, "Tailor") as factory:
            summary = orchestrator.run(args, self.directory / "state.json")
            factory.assert_not_called()
            self.assertEqual(summary["llm_calls"], 0)
        client = Mock()
        client.chat.completions.create.return_value.choices = [
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(VALID_PATCH)))
        ]
        with patch("openai.OpenAI", return_value=client) as factory:
            worker = Tailor(BASE, FACTS, "sample skill", 1)
            self.assertEqual(worker.run(sample()), VALID_PATCH)
            self.assertEqual(worker.run(sample()), {"operations": []})
            factory.assert_called_once_with(max_retries=0, timeout=30)
            client.chat.completions.create.assert_called_once()
            messages = client.chat.completions.create.call_args.kwargs["messages"]
            self.assertIn("sample skill", messages[0]["content"])
            self.assertEqual(json.loads(messages[1]["content"])["job_description"], "Python")

    def test_sync_oauth_service_account_and_fallback(self):
        target = self.directory / "resume.md"
        for credential in ("GOOGLE_OAUTH_TOKEN_JSON", "GOOGLE_SERVICE_ACCOUNT_JSON"):
            with self.subTest(credential=credential), patch.dict(os.environ, {
                "GOOGLE_DOC_ID": "sample", credential: "{}",
            }), patch("google.oauth2.credentials.Credentials.from_authorized_user_info"), \
                    patch("google.oauth2.service_account.Credentials.from_service_account_info"), \
                    patch("google.auth.transport.requests.AuthorizedSession") as session:
                response = session.return_value.__enter__.return_value.get.return_value
                response.content = BASE.encode()
                self.assertEqual(sync_docs.sync_docs(target), target)
                self.assertEqual(target.read_text(), BASE)
        with patch.dict(os.environ, {"GOOGLE_DOC_ID": "sample"}):
            self.assertEqual(sync_docs.sync_docs(target), target)
            self.assertEqual(target.read_text(), BASE)

    def test_guard_and_profile_checks(self):
        check_inputs(BASE, FACTS, PROFILE)
        for fields in ({"start_date": "2027-02-30"},
                       {"work_authorized_us": "No", "requires_sponsorship_now": "No"}):
            with self.assertRaises(ValueError):
                check_inputs(BASE, FACTS, {**PROFILE, "fields": fields})
        with patch.dict(os.environ, {"DRY_RUN_SUBMIT": "false"}):
            with self.assertRaises(ValueError):
                form_fill.form_fill(sample(), PROFILE, self.directory)

    def test_invalid_json_names_secret_without_exposing_value(self):
        for key in ("MASTER_FACTS_JSON", "JOB_PROFILE_JSON"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "private-value"}):
                with self.assertRaisesRegex(orchestrator.ConfigurationError, key) as caught:
                    orchestrator.input_json(key, "unused.json")
                self.assertNotIn("private-value", str(caught.exception))

    def test_role_templates_share_call_budget(self):
        quant_job = ingest.make_job("Summer 2027 Quant Research Intern", "Example",
                                   "Boston, MA", URL + "/quant", JD)
        adjacent = ingest.make_job("Summer 2027 Systematic Trading Intern", "Example",
                                   "Boston, MA", URL + "/trading", JD)
        self.assertTrue(quant_job.is_quant)
        self.assertTrue(adjacent.is_quant)
        self.assertFalse(sample().is_quant)
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        resume_dir = self.directory / "resume"
        resume_dir.mkdir()
        software = resume_dir / "base_resume.md"
        quant = resume_dir / "quant_resume.local.md"
        software.write_text(BASE)
        quant.write_text(BASE.replace("Analyzed a dataset", "Backtested a strategy"))
        used = []

        def model_run(worker, job):
            used.append((worker.base, worker.remaining))
            if worker.remaining:
                worker.remaining -= 1
            return {"operations": []}

        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "private_path", return_value=software), \
                patch.object(orchestrator, "input_json", side_effect=[[{}], FACTS, {"fields": {}, "portals": {}}]), \
                patch.object(orchestrator, "ingest", return_value=([sample(), quant_job], 0)), \
                patch.dict(os.environ, {"MAX_LLM_CALLS_PER_RUN": "1", "RESUME_TAILOR_SKILL": "test"}), \
                patch.object(Tailor, "run", model_run):
            summary = orchestrator.run(args, self.directory / "state.json")
        self.assertEqual(used, [(software.read_text(), 1), (quant.read_text(), 0)])
        self.assertEqual(summary["llm_calls"], 1)

    def test_browser_pipeline_and_notification(self):
        html = """<script>document.body.replaceChildren()</script>
        <form action="https://example.test/submit" method="post">
          <label>First name <input id="first" required></label>
          <label>Resume <input type="file" id="resume" required></label>
          <button type="submit">Submit</button>
        </form>"""
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/html"
        response._content = html.encode()
        job = sample()
        state = self.directory / "seen_jobs.json"
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        base = self.directory / "base.md"
        base.write_text(BASE)
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "private_path", return_value=base), \
                patch.object(orchestrator, "input_json", side_effect=[[{}], FACTS, PROFILE]), \
                patch.object(orchestrator, "ingest", return_value=([job], 0)), \
                patch.object(Tailor, "run", return_value=VALID_PATCH), \
                patch.object(form_fill.requests, "get", return_value=response) as get:
            summary = orchestrator.run(args, state)
        get.assert_called_once_with(URL, timeout=15, allow_redirects=False)
        self.assertTrue(summary["jobs"][0].get("draft_ready"), summary)
        self.assertFalse(summary["jobs"][0]["submitted"])
        output = self.directory / "artifacts" / job.job_hash
        self.assertTrue((output / "draft.png").read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(json.loads(state.read_text())[job.job_hash]["status"], "draft_ready")
        with patch.dict(os.environ, {"NOTIFY_WEBHOOK_URL": "https://example.test/hook"}), \
                patch.object(notify.requests, "post") as post:
            post.return_value.status_code = 204
            notify.notify(summary)
            post.assert_called_once_with("https://example.test/hook", json=summary,
                                         timeout=10, allow_redirects=False)
        result = {"draft_ready": True, "submitted": True, "portal_url": URL,
                  "screenshot": "draft.png", "reason": "review_required"}
        with self.assertRaises(Exception):
            verify(job, BASE, FACTS, VALID_PATCH, apply_patch(BASE, VALID_PATCH, FACTS), result, output)

    def test_null_ats_fields_and_multi_locations_do_not_crash_or_drop_jobs(self):
        gh = {"type": "greenhouse", "board": "ex", "company": "Ex"}
        gh_payload = {"jobs": [
            {"title": "Summer 2027 Software Engineer Intern", "location": None,
             "absolute_url": URL + "/1", "content": None, "internal_job_id": 1},
            {"title": "Summer 2027 Software Engineer Intern", "location": {"name": None},
             "absolute_url": URL + "/2", "content": None, "internal_job_id": 2},
            {"title": "Summer 2027 Software Engineer Intern", "location": {"name": "Austin"},
             "absolute_url": URL + "/3", "content": None, "internal_job_id": 3},
            {"title": "Summer 2027 Software Engineer Intern", "location": {"name": "Boston, MA"},
             "absolute_url": URL + "/4", "content": JD, "internal_job_id": None},
        ]}
        with patch.object(ingest, "fetch_feed", return_value=SimpleNamespace(json=lambda: gh_payload)):
            jobs, errors = ingest.ingest([gh], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual([job.url for job in jobs], [URL + "/3"])

        lv = {"type": "lever", "board": "ex", "company": "Ex"}
        lv_payload = [
            {"text": "Summer 2027 Software Engineer Intern", "description": None, "lists": None,
             "categories": {"location": "Toronto, Canada", "allLocations": ["Mountain View"]},
             "applyUrl": URL + "/lv1"},
            {"text": "Summer 2027 Quant Intern", "description": None,
             "lists": [{"text": "Details", "content": None}], "categories": None,
             "applyUrl": URL + "/lv2"},
        ]
        with patch.object(ingest, "fetch_feed", return_value=SimpleNamespace(json=lambda: lv_payload)):
            jobs, errors = ingest.ingest([lv], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual([job.url for job in jobs], [URL + "/lv1"])

        ash = {"type": "ashby", "board": "ex", "company": "Ex"}
        ash_payload = {"jobs": [
            {"title": "Summer 2027 Software Engineer Intern", "location": "Toronto, Canada",
             "secondaryLocations": [{"location": "Palo Alto", "address": {"postalAddress": {"addressCountry": "US"}}}],
             "descriptionHtml": None, "applyUrl": URL + "/ash1"},
            {"title": "Summer 2027 Software Engineer Intern", "location": None,
             "descriptionHtml": None, "applyUrl": URL + "/ash2"},
        ]}
        with patch.object(ingest, "fetch_feed", return_value=SimpleNamespace(json=lambda: ash_payload)):
            jobs, errors = ingest.ingest([ash], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual([job.url for job in jobs], [URL + "/ash1"])

        sr = {"type": "smartrecruiters", "board": "ex", "company": "Ex"}
        sr_list = {"content": [{"id": "1", "name": "Summer 2027 Software Engineer Intern",
                                "location": {"city": "Austin", "region": "TX", "country": "us"},
                                "releasedDate": "2027-01-01"}]}
        sr_detail = {"applyUrl": URL + "/sr1", "jobAd": {"sections": {"jobDescription": None, "qualifications": None}}}
        with patch.object(ingest, "fetch_feed", side_effect=[
            SimpleNamespace(json=lambda: sr_list),
            SimpleNamespace(json=lambda: sr_detail),
        ]):
            jobs, errors = ingest.ingest([sr], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual([job.url for job in jobs], [URL + "/sr1"])

    def test_us_location_matching_expands_cities_and_rejects_foreign_codes(self):
        for loc in ("Austin", "Mountain View", "Palo Alto", "San Jose", "Minneapolis",
                    "Denver", "Atlanta", "Ontario, CA", "Berlin, NH",
                    "Toronto, Canada; New York, NY", "Jr. Engineer"):
            with self.subTest(loc=loc):
                expected = loc != "Jr. Engineer"
                self.assertEqual(ingest.is_us_location(loc), expected)
        for loc in ("Toronto, CA", "Berlin, DE", "Bangalore, IN", "Jakarta, ID", "London, UK"):
            with self.subTest(loc=loc):
                self.assertFalse(ingest.is_us_location(loc))

    def test_midnight_eastern_window_keeps_late_evening_postings(self):
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        eastern = ZoneInfo("America/New_York")
        # 2027-01-02 00:15 EST == 2027-01-02 05:15 UTC
        now = datetime(2027, 1, 2, 5, 15, tzinfo=timezone.utc)
        self.assertTrue(ingest.in_eastern_window("2027-01-02T04:55:00+00:00", now, eastern))
        self.assertFalse(ingest.in_eastern_window("2027-01-01T15:00:00+00:00",
                                                  datetime(2027, 1, 2, 7, 0, tzinfo=timezone.utc), eastern))

    def test_sheets_handles_middle_dot_hyperlink_bad_cells_and_keeps_url_only_dedup(self):
        listings = [
            {"company": "Acme · Labs", "title": "SWE · Platform Intern",
             "location": "Remote · US", "url": URL + "/1", "posted_at": "2027-01-01"},
            # Same company, title, location, different URL -> MUST both appear in Sheets (#12)
            {"company": "Acme · Labs", "title": "SWE · Platform Intern",
             "location": "Remote · US", "url": URL + "/2", "posted_at": "2027-01-01"},
        ]
        markdown, added = job_tracker.merge("", listings)
        # Keep both distinct openings even with identical company/title/location.
        self.assertEqual(added, 2)
        self.assertIn(" &#183; ", markdown)
        legacy = markdown.replace(" &#183; ", " · ")
        self.assertEqual(sync_sheets.tracker_rows(markdown), sync_sheets.tracker_rows(legacy))
        self.assertEqual(len(sync_sheets.tracker_rows(markdown)), 2)
        self.assertEqual(sync_sheets.tracker_rows(markdown)[0][1:4],
                         ["Acme · Labs", "SWE · Platform Intern", "Remote · US"])

        dup_rows = [
            ["2027-01-01", "Acme", "SWE Intern", "Boston, MA", URL + "/a", "Not applied", ""],
            ["2027-01-01", "Acme", "SWE Intern", "Boston, MA", URL + "/b", "Not applied", ""],
            ["2027-01-01", "Acme", "SWE Intern", "Boston, MA", URL + "/c", "Not applied", ""],
        ]
        session = Mock()
        current = Mock()
        current.json.return_value = {"values": [
            sync_sheets.HEADERS,
            ["2027-01-01", "Acme", "SWE Intern", "Boston, MA", f'=HYPERLINK("{URL}/a","Apply ↗")', "Saved", ""],
            ["2027-01-01", "Acme", "Manual", "NYC", "TBD", "Saved", ""],
        ]}
        metadata = Mock()
        metadata.json.return_value = {"sheets": [{"properties": {"sheetId": 1, "title": "Jobs"}}]}
        session.get.side_effect = [current, metadata]
        self.assertEqual(sync_sheets.sync_missing(session, "sheet_test", dup_rows), 2)
        self.assertEqual(session.get.call_args_list[0].kwargs["params"], {"valueRenderOption": "FORMULA"})

    def test_run_failed_and_notify_behavior(self):
        self.assertFalse(orchestrator.run_failed({
            "feed_errors": 1, "feed_sources_succeeded": 1369,
            "boards_checked": 1370, "boards_failed": 1, "top_level_failures": 0, "jobs": [],
        }))
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 1, "feed_sources_succeeded": 1369,
            "boards_checked": 1370, "boards_failed": 0, "top_level_failures": 1, "jobs": [],
        }))
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 5, "feed_sources_succeeded": 10,
            "boards_checked": 15, "boards_failed": 5, "top_level_failures": 0, "jobs": [],
        }))
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 0, "jobs": [{"error": "RuntimeError"}],
        }))
