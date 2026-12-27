"""Find public Handshake leads in the Brave index and add them to a review tab."""

import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from ingest import COOP, INTERN, ambiguous_role, description_category, lines, terms, title_category
from sync_sheets import AuthorizedSession, SCOPE, service_account, sync_missing

TAB = "Handshake Leads"
API = "https://api.search.brave.com/res/v1/web/search"
QUERIES = (
    '"software engineering intern" OR "software engineer intern"',
    '"machine learning intern" OR "AI intern" OR "applied scientist intern"',
    '"quantitative intern" OR "quant intern" OR "risk intern" OR "quantitative modeling"',
)
PUBLIC_JOB = re.compile(r"/public/jobs/([0-9]+)/?")
DEADLINE = re.compile(r"apply by ([A-Za-z]+ \d{1,2}, \d{4})", re.I)


def to_row(item, today):
    url = urlsplit(item.get("url", ""))
    match = PUBLIC_JOB.fullmatch(url.path)
    if url.scheme != "https" or url.netloc.lower() != "app.joinhandshake.com" or not match:
        return None
    parts = " ".join(lines(item.get("title", ""))).rsplit(" | ", 2)
    if len(parts) != 3 or parts[2].casefold() != "handshake":
        return None
    title, company, _ = parts
    description = " ".join(lines(item.get("description", "")))
    if not (INTERN.search(title) or COOP.search(title)):
        return None
    if not title_category(title) and not (ambiguous_role(title) and description_category(description)):
        return None
    seasons = terms(title) or terms(description)
    if ("summer", "2027") not in seasons and not (
        ("fall", "2027") in seasons and COOP.search(title)
    ):
        return None
    deadline = DEADLINE.search(description)
    if deadline:
        try:
            value = deadline[1]
            closes = None
            for fmt in ("%B %d, %Y", "%b %d, %Y"):
                try:
                    closes = datetime.strptime(value, fmt).date()
                    break
                except ValueError:
                    continue
            if closes and closes < today:
                return None
        except OverflowError:
            return None
    link = "https://app.joinhandshake.com/public/jobs/" + match[1]
    return ["", company, title, "", link, "Needs review", "Public search lead. Verify location and deadline."]


def discover(key, today):
    found = {}
    failed = 0
    for query in QUERIES:
        try:
            response = requests.get(
                API, headers={"X-Subscription-Token": key, "Accept": "application/json"},
                params={
                    "q": f'site:app.joinhandshake.com/public/jobs ("Summer 2027" OR "Fall 2027") ({query})',
                    "country": "US", "search_lang": "en", "count": 20,
                },
                timeout=15, allow_redirects=False,
            )
            if response.status_code != 200:
                failed += 1
                print(f"Handshake index search failed with HTTP {response.status_code}.")
                continue
            results = response.json().get("web", {}).get("results", [])
            for item in results:
                row = to_row(item, today)
                if row:
                    found[row[4]] = row
        except (requests.RequestException, ValueError) as error:
            failed += 1
            print(f"Handshake index search failed ({type(error).__name__}).")
    if failed == len(QUERIES):
        raise RuntimeError("All Handshake index searches failed.")
    return list(found.values())


def main():
    key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
    if not key:
        raise SystemExit("Set BRAVE_SEARCH_API_KEY before enabling Handshake discovery.")
    spreadsheet = os.environ.get("JOB_SHEET_ID", "")
    info = os.environ.get("GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet) or not info:
        raise SystemExit("Configure the existing spreadsheet variable and Sheets credential first.")
    credentials = service_account.Credentials.from_service_account_info(json.loads(info), scopes=[SCOPE])
    rows = discover(key, datetime.now(timezone.utc).date())
    if not rows:
        print("No public Handshake leads matched this run.")
        return
    with AuthorizedSession(credentials) as session:
        count = sync_missing(session, spreadsheet, rows, tab=TAB)
    print(f"Added {count} public Handshake leads to Google Sheets.")


if __name__ == "__main__":
    main()
