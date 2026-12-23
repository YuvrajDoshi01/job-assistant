import re
from urllib.parse import urlsplit

import requests
from playwright.sync_api import sync_playwright

from common import require_dry_run

SENSITIVE = re.compile(
    r"signature|e[\s_-]?sign|signed|certif|attest|password|social[\s_-]*security|\bssn\b", re.I
)


def form_fill(job, profile, directory):
    require_dry_run()
    result = {"draft_ready": False, "submitted": False, "portal_url": job.url,
              "screenshot": None, "reason": "portal_mapping_required"}
    portal = profile["portals"].get(urlsplit(job.url).hostname)
    if not portal:
        return result

    response = requests.get(job.url, timeout=15, allow_redirects=False)
    if response.status_code != 200 or "text/html" not in response.headers.get("Content-Type", ""):
        result["reason"] = "manual_navigation_required"
        return result

    screenshot = directory / "draft.png"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(timeout=15000)
        try:
            context = browser.new_context(java_script_enabled=False, service_workers="block",
                                          accept_downloads=False)
            context.set_default_timeout(3000)
            context.route_web_socket("**/*", lambda socket: socket.close())
            served = False

            def route_request(route):
                nonlocal served
                if not served and route.request.url == job.url and route.request.method == "GET":
                    served = True
                    route.fulfill(
                        status=200, body=response.content, content_type="text/html",
                        headers={"Content-Security-Policy": "default-src 'none'; "
                                 "style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'"},
                    )
                else:
                    route.abort()

            context.route("**/*", route_request)
            page = context.new_page()
            try:
                page.goto(job.url, wait_until="domcontentloaded", timeout=10000)
            except Exception:
                # A browser can normalize a URL before routing it.
                if not served:
                    result["reason"] = "manual_navigation_required"
                    return result
                raise
            context.set_offline(True)
            form = page.locator(portal["form"]).and_(page.locator("form"))
            if form.count() != 1 or not form.is_visible():
                page.screenshot(path=str(screenshot), full_page=True, timeout=8000)
                result.update(screenshot="draft.png", reason="manual_form_required")
                return result
            missing = False
            for key, selector in portal["fields"].items():
                field = form.locator(selector)
                if key not in profile["fields"] or field.count() != 1 or not field.is_visible():
                    missing = True
                    continue
                tag, field_type, label, limit = field.evaluate(
                    """node => [node.tagName, node.type, [node.name, node.id,
                    node.getAttribute('aria-label'), node.placeholder,
                    ...Array.from(node.labels || [], item => item.textContent)].join(' '),
                    node.maxLength]"""
                )
                value = profile["fields"][key]
                if SENSITIVE.search(f"{key} {label}") or (
                    tag == "TEXTAREA" and len(value) > (limit if limit > 0 else 250)
                ):
                    missing = True
                    continue
                if tag == "SELECT":
                    field.select_option(label=value)
                elif tag == "TEXTAREA" or (tag == "INPUT" and field_type in
                                            {"text", "email", "tel", "url", "date", "number"}):
                    field.fill(value)
                else:
                    missing = True

            resume = form.locator(portal["resume"]).and_(form.locator('input[type="file"]'))
            if resume.count() == 1:
                resume.set_input_files(str(directory / "resume.pdf"))
            else:
                missing = True
            valid = form.evaluate(
                "node => Array.from(node.elements).every(field => !field.willValidate || field.validity.valid)"
            )
            page.screenshot(path=str(screenshot), full_page=True, timeout=8000)
        finally:
            browser.close()

    ready = valid and not missing
    result.update(draft_ready=ready, screenshot="draft.png",
                  reason="review_required" if ready else "manual_fields_required")
    return result
