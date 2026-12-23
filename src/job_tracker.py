import argparse
import json
import re
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

from common import ROOT, read, write
from ingest import canonical_url, digest

TRACKER = ROOT / "JOB_TRACKER.local.md"
HEADER = """# Job tracker

Open the links to apply manually. Change a job's checkbox from [ ] to [x] after
applying. Keep checked rows in this file to preserve your application history.

## Listings
"""
IDENTITY = re.compile(r"<!-- job:([a-f0-9]{64}) url:([a-f0-9]{64}) -->")


def merge(current, listings):
    known_jobs, known_urls = set(), set()
    for job_id, url_id in IDENTITY.findall(current):
        known_jobs.add(job_id)
        known_urls.add(url_id)

    lines = []
    for listing in listings:
        url = canonical_url(listing["url"])
        fields = ("company", "title", "location")
        parts = [" ".join(listing[key].split()) for key in fields]
        job_id = digest("|".join(" ".join(re.findall(r"\w+", part.lower())) for part in parts))
        url_id = digest(url)
        if job_id in known_jobs or url_id in known_urls:
            continue
        label = " · ".join(parts)
        label = re.sub(r'([\\*_{}\[\]()<>!#&])', r'\\\1', label)
        target = quote(url, safe=":/?=&%+@,;~-")
        lines.append(f"- [ ] {label} · [Apply]({target}) <!-- job:{job_id} url:{url_id} -->")
        known_jobs.add(job_id)
        known_urls.add(url_id)

    current = current or HEADER
    if not lines:
        return current, 0
    prefix, heading, previous = current.partition("## Listings\n")
    if not heading:
        raise ValueError("Tracker heading is missing")
    updated = prefix + heading + "\n" + "\n".join(lines) + "\n" + previous.lstrip("\n")
    return updated, len(lines)


def load_listings(path):
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            with archive.open("matched-jobs.json") as stream:
                listings = json.load(stream)
    else:
        listings = read(path)
    if not isinstance(listings, list):
        raise ValueError("Expected a matched-jobs JSON list")
    return listings


def main():
    parser = argparse.ArgumentParser(description="Import application links into your local checklist")
    parser.add_argument("reports", type=Path, nargs="+", help="matched-jobs ZIP or extracted JSON")
    args = parser.parse_args()
    current = TRACKER.read_text(encoding="utf-8") if TRACKER.exists() else ""
    listings = [item for report in args.reports for item in load_listings(report)]
    updated, added = merge(current, listings)
    if updated != current:
        write(TRACKER, updated)
    print(f"Added {added} new links to {TRACKER.name}")


if __name__ == "__main__":
    main()
