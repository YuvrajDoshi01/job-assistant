import argparse
import fcntl
import json
import re
from pathlib import Path
from urllib.parse import quote
import os
import signal
import sys

from common import ROOT, cap, dump, private_path, read, require_dry_run, write
from ingest import ingest, select_new
from job_tracker import select_untracked
from notify import notify
from sync_docs import sync_docs
from tailor import Tailor, apply_patch, render_pdf
from verify import check_inputs, verify


class ConfigurationError(ValueError):
    pass


class RunTimeout(BaseException):
    pass


def timed_out(signum, frame):
    raise RunTimeout("Run timeout reached")


def input_json(env, relative):
    raw = os.environ.get(env)
    source = env if raw else relative
    try:
        return json.loads(raw) if raw else read(private_path(relative))
    except json.JSONDecodeError as error:
        raise ConfigurationError(
            f"{source} contains invalid JSON at line {error.lineno}, column {error.colno}. "
            "Use the complete JSON contents without Markdown code fences."
        ) from None


def report_matches(jobs):
    listings = [{"company": job.company, "title": job.title, "location": job.location,
                 "url": job.url, "posted_at": job.posted_at} for job in jobs]
    if listings:
        write(ROOT / "artifacts/matched-jobs.json", dump(listings))
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write(f"## New matching jobs ({len(listings)})\n\n")
            for listing in listings[:100]:
                label = " · ".join(" ".join(listing[key].split())[:140]
                                   for key in ("company", "title", "location"))
                label = re.sub(r"([\\`*_{}\[\]()<>!#&])", r"\\\1", label)
                url = quote(listing["url"], safe=":/?=&%+@,;~-")
                posted = listing["posted_at"][:10] if listing["posted_at"] else "Posting date unavailable"
                stream.write(f"- {posted} · {label} · [Open application]({url})\n")
            if len(listings) > 100:
                stream.write("\nDownload the matched-jobs artifact for the full list.\n")
    return listings


def run(args, state_path):
    jobs_cap = cap("MAX_NEW_JOBS_PER_RUN", 5)
    calls_cap = cap("MAX_LLM_CALLS_PER_RUN", 15)
    try:
        seen = read(state_path) if state_path.exists() else {}
    except json.JSONDecodeError as error:
        raise ConfigurationError(
            f"state/seen_jobs.json contains invalid JSON at line {error.lineno}, "
            f"column {error.colno}."
        ) from None
    feeds = input_json("JOB_ASSISTANT_FEEDS_JSON", "config/feeds.json")
    if not isinstance(feeds, list):
        raise ConfigurationError("JOB_ASSISTANT_FEEDS_JSON must be a JSON array")
    if os.environ.get("JOB_ASSISTANT_FEEDS_JSON"):
        feeds = read(ROOT / "config/feeds.json") + feeds
    if os.environ.get("JOB_BOARD_ALERTS_JSON"):
        try:
            alerts = json.loads(os.environ["JOB_BOARD_ALERTS_JSON"])
        except json.JSONDecodeError:
            raise ConfigurationError("job_board_alerts must contain a JSON array") from None
        if not isinstance(alerts, list):
            raise ConfigurationError("job_board_alerts must contain a JSON array")
        feeds = [{"type": "board_alerts", "listings": alerts}, *feeds]
    links_only = getattr(args, "links_only", False)
    seen_for_ingest = seen
    if links_only:
        seen_for_ingest = {key: {**value, "status": "reviewed"} if value["status"] == "reported" else value
                           for key, value in seen.items()}
    ingest_diagnostics = {}
    if os.environ.get("JOB_TRACKER_ENABLED") == "true" and not args.ingest_only:
        snapshot = Path(os.environ["JOB_TRACKER_PATH"]).read_text(encoding="utf-8")
        scanned, feed_errors = ingest(feeds, {}, None, diagnostics=ingest_diagnostics)
        scanned = select_untracked(scanned, snapshot, os.environ["JOB_TRACKER_SINCE"])
        tracker_input = [{"company": job.company, "title": job.title, "location": job.location,
                          "url": job.url, "posted_at": job.posted_at} for job in scanned]
        if tracker_input:
            write(ROOT / "artifacts/tracker-input.json", dump(tracker_input))
        jobs = select_new(scanned, seen_for_ingest, None)
    else:
        jobs, feed_errors = ingest(feeds, seen_for_ingest, jobs_cap if args.ingest_only else None,
                                  diagnostics=ingest_diagnostics)
    summary = {"matched": len(jobs), "feed_errors": feed_errors, **ingest_diagnostics, "llm_calls": 0, "jobs": []}
    if args.ingest_only:
        return summary
    batch = ingest_diagnostics.get("greenhouse_batch")
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if batch and summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as stream:
            stream.write(f"## Greenhouse batch {batch['number']}/{batch['total_batches']}\n\n")
            for key in ("scheduled", "succeeded", "unavailable", "failed", "deferred",
                        "rate_limits", "final_requests_per_second"):
                stream.write(f"- {key.capitalize()}: {batch[key]}\n")
            stream.write("\n")
    if os.getenv("GITHUB_STEP_SUMMARY") or links_only:
        summary["listings"] = report_matches(jobs)
    if links_only:
        for job in jobs:
            seen[job.job_hash] = {"url_hash": job.url_hash, "status": "reported"}
        if jobs:
            write(state_path, dump(seen))
        return summary
    if not jobs:
        return summary

    quant_path = ROOT / "resume/quant_resume.local.md"
    default_path = None
    facts = input_json("MASTER_FACTS_JSON", "data/master_facts.json")
    profile = input_json("JOB_PROFILE_JSON", "config/profile.json")
    skill = os.environ.get("RESUME_TAILOR_SKILL") or private_path(
        "skills/resume_tailor_skill.md"
    ).read_text(encoding="utf-8")
    workers = {}
    remaining = calls_cap
    from form_fill import form_fill

    for job in sorted(jobs, key=lambda item: item.priority)[:jobs_cap]:
        directory = ROOT / "artifacts" / job.job_hash
        try:
            if job.is_quant and quant_path.is_file():
                path = quant_path
            else:
                if default_path is None:
                    default_path = private_path("resume/base_resume.md") if args.no_sync else sync_docs()
                path = default_path
            if path not in workers:
                base = path.read_text(encoding="utf-8")
                check_inputs(base, facts, profile)
                workers[path] = Tailor(base, facts, skill, remaining)
            tailor = workers[path]
            base = tailor.base
            tailor.remaining = remaining
            try:
                patch = tailor.run(job)
            finally:
                remaining = tailor.remaining
            markdown = apply_patch(base, patch, facts)
            directory.mkdir(parents=True, exist_ok=True)
            write(directory / "resume.md", markdown)
            write(directory / "patch.json", dump(patch))
            temp_pdf = directory / "resume.tmp"
            try:
                render_pdf(markdown, temp_pdf)
                temp_pdf.replace(directory / "resume.pdf")
            finally:
                temp_pdf.unlink(missing_ok=True)
            result = form_fill(job, profile, directory)
            entry = verify(job, base, facts, patch, markdown, result, directory)
            write(directory / "draft.json", dump(entry))
            status = "draft_ready" if entry["draft_ready"] else "skipped"
            seen[job.job_hash] = {"url_hash": job.url_hash, "status": status}
            write(state_path, dump(seen))
            summary["jobs"].append(entry)
        except RunTimeout:
            raise
        except Exception as error:
            summary["jobs"].append({"job_title": job.title, "company": job.company,
                                    "error": type(error).__name__})

    summary["llm_calls"] = calls_cap - remaining
    return summary


def run_failed(summary):
    if any("error" in item for item in summary["jobs"]):
        return True
    if not summary.get("feed_errors"):
        return False
    if not summary.get("feed_sources_succeeded", 0):
        return True
    if summary.get("top_level_failures", 0) > 0:
        return True
    checked = summary.get("boards_checked", 0)
    failed = summary.get("boards_failed", 0)
    return failed > 2 and failed * 10 >= checked


def main():
    parser = argparse.ArgumentParser(description="Prepare Summer 2027 job application drafts")
    parser.add_argument("--ingest-only", action="store_true", help="Count new eligible postings")
    parser.add_argument("--links-only", action="store_true", help="Report application links without drafting")
    parser.add_argument("--no-sync", action="store_true", help="Use the local base resume")
    args = parser.parse_args()
    state = ROOT / "state/seen_jobs.json"
    try:
        require_dry_run()
        timeout = cap("RUN_TIMEOUT_SEC", 420)
        if timeout == 0:
            raise ValueError("RUN_TIMEOUT_SEC must be positive")
        signal.signal(signal.SIGALRM, timed_out)
        signal.alarm(timeout)
        state.parent.mkdir(parents=True, exist_ok=True)
        with state.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            summary = run(args, state)
            counts = {key: value for key, value in summary.items() if key not in {"jobs", "listings"}}
            print(dump({**counts, "jobs": len(summary["jobs"]),
                        "job_errors": sum("error" in item for item in summary["jobs"])}))
            failed = run_failed(summary)
            if not args.ingest_only and (summary["matched"] or failed):
                notify(summary)
            if summary["feed_errors"] and not failed:
                print(f"::warning::{summary['feed_errors']} partial feed error(s); "
                      f"{summary.get('feed_sources_succeeded', 0)} source(s) completed.")
            return int(failed)
    except ConfigurationError as error:
        print(f"Run failed. {error}", file=sys.stderr)
        return 1
    except (Exception, RunTimeout, KeyboardInterrupt) as error:
        print(f"Run failed ({type(error).__name__})", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
