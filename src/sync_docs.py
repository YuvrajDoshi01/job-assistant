import argparse
import json
import os
import re
import sys
from pathlib import Path

from common import ROOT, private_path, write

SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def sync_docs(output=None):
    target = output or ROOT / "resume/base_resume.md"
    doc_id = os.environ.get("GOOGLE_DOC_ID")
    if not doc_id:
        return private_path("resume/base_resume.md") if output is None else target
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
        from google.oauth2.credentials import Credentials

        if not re.fullmatch(r"[\w-]+", doc_id):
            raise ValueError("Invalid Google document ID")
        service_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
        service_file = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        oauth_json = os.getenv("GOOGLE_OAUTH_TOKEN_JSON")
        oauth_file = os.getenv("GOOGLE_OAUTH_TOKEN_FILE")
        if service_json or service_file:
            info = json.loads(service_json or Path(service_file).read_text())
            credentials = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        elif oauth_json or oauth_file:
            info = json.loads(oauth_json or Path(oauth_file).read_text())
            credentials = Credentials.from_authorized_user_info(info, scopes=[SCOPE])
        else:
            raise ValueError("Missing Google credentials")
        with AuthorizedSession(credentials) as session:
            response = session.get(
                f"https://www.googleapis.com/drive/v3/files/{doc_id}/export",
                params={"mimeType": "text/markdown"}, timeout=20,
            )
        response.raise_for_status()
        markdown = response.content.decode("utf-8-sig")
        if not markdown.strip():
            raise ValueError("Empty Google export")
        write(target, markdown)
        return target
    except Exception as error:
        fallback = private_path("resume/base_resume.md") if output is None else target
        if not fallback.is_file():
            raise RuntimeError("Google export failed and no local resume exists") from None
        print(f"Google export unavailable ({type(error).__name__}); using local resume", file=sys.stderr)
        return fallback


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Pull the base resume from Google Docs")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        path = sync_docs(args.output)
        if not path.is_file():
            raise ValueError("Missing local resume")
        print("Base resume available")
    except (RuntimeError, ValueError, OSError) as error:
        sys.exit(str(error))
