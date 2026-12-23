import os
from urllib.parse import urlsplit

import requests


def notify(summary):
    webhook = os.environ.get("NOTIFY_WEBHOOK_URL")
    if not webhook:
        return
    url = urlsplit(webhook)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Webhook must use HTTPS")
    response = requests.post(webhook, json=summary, timeout=10, allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise ValueError("Webhook rejected summary")
