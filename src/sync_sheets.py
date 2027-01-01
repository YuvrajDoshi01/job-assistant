"""Insert newly tracked jobs at the top of a private Google Sheet."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from ingest import canonical_url
from job_tracker import IDENTITY, POSTED, listing_fields

HEADERS = ["Posted", "Company", "Role", "Location", "Apply URL", "Status", "Notes"]
TAB = "Jobs"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
ROW = re.compile(r"^- \[([ xX])\] (.*?) · \[Apply\]\((https://[^ )]+)\) ")
HYPERLINK = re.compile(r'^=HYPERLINK\("((?:[^"]|"")*)"', re.I)


def sheet_url(value):
    text = str(value).strip()
    match = HYPERLINK.match(text)
    if match:
        return match[1].replace('""', '"')
    return text


def tracker_rows(markdown):
    result = []
    for line in markdown.splitlines():
        identity = IDENTITY.search(line)
        if not identity:
            continue
        match = ROW.match(line)
        if not match:
            raise ValueError("A job tracker row could not be read")
        checked, label, url = match.groups()
        company, role, location = listing_fields(label, url, identity[1])
        date = POSTED.search(line)
        result.append([
            date[1][:10] if date else "", company, role, location, canonical_url(url),
            "Applied" if checked.lower() == "x" else "Not applied", "",
        ])
    return result


def sync_missing(session, spreadsheet_id, rows):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
        raise ValueError("Use the spreadsheet ID from the Google Sheets link")
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
    values_url = base + "/values/" + quote(f"{TAB}!A1:G", safe="")
    response = session.get(values_url, params={"valueRenderOption": "FORMULA"}, timeout=30)
    response.raise_for_status()
    existing = response.json().get("values", [])
    if existing and [str(cell).strip() for cell in existing[0]] != HEADERS:
        raise ValueError("The Jobs tab header does not match the job tracker")
    known = set()
    for row in existing[1:]:
        if len(row) >= 5 and row[4]:
            try:
                known.add(canonical_url(sheet_url(row[4])))
            except ValueError:
                continue
    pending = []
    for row in rows:
        if row[4] not in known:
            pending.append(row)
            known.add(row[4])
    if not existing:
        response = session.put(
            values_url, params={"valueInputOption": "RAW"},
            json={"values": [HEADERS, *pending]}, timeout=45,
        )
        response.raise_for_status()
    elif pending:
        metadata = session.get(base, params={"fields": "sheets(properties(sheetId,title))"}, timeout=30)
        metadata.raise_for_status()
        sheet_id = next(
            sheet["properties"]["sheetId"] for sheet in metadata.json()["sheets"]
            if sheet["properties"]["title"] == TAB
        )
        body = {"requests": [
            {"insertDimension": {
                "range": {"sheetId": sheet_id, "dimension": "ROWS",
                          "startIndex": 1, "endIndex": 1 + len(pending)},
                "inheritFromBefore": False,
            }},
            {"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 1, "columnIndex": 0},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": cell}}
                                     for cell in row]} for row in pending],
                "fields": "userEnteredValue",
            }},
        ]}
        response = session.post(base + ":batchUpdate", json=body, timeout=45)
        response.raise_for_status()
    return len(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tracker", type=Path)
    args = parser.parse_args()
    spreadsheet_id = os.environ["JOB_SHEET_ID"]
    info = json.loads(os.environ["GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON"])
    credentials = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
    rows = tracker_rows(args.tracker.read_text(encoding="utf-8"))
    with AuthorizedSession(credentials) as session:
        count = sync_missing(session, spreadsheet_id, rows)
    print(f"Added {count} jobs to Google Sheets")


if __name__ == "__main__":
    main()
