import re
from datetime import date

from jsonschema import validate

from common import require_dry_run
from tailor import apply_patch

FACTS = {
    "type": "object", "required": ["resume_bullets"],
    "properties": {"resume_bullets": {"type": "array", "items": {
        "type": "object", "required": ["id", "text", "replaces"],
        "additionalProperties": False,
        "properties": {key: {"type": "string", "minLength": 1}
                       for key in ("id", "text", "replaces")},
    }}},
}
PROFILE = {
    "type": "object", "required": ["fields", "portals"], "additionalProperties": False,
    "properties": {
        "fields": {"type": "object", "additionalProperties": {"type": "string"}},
        "portals": {"type": "object", "additionalProperties": {
            "type": "object", "required": ["form", "resume", "fields"],
            "additionalProperties": False,
            "properties": {"form": {"type": "string"}, "resume": {"type": "string"},
                           "fields": {"type": "object", "additionalProperties": {"type": "string"}}},
        }},
    },
}
DRAFT = {
    "type": "object", "additionalProperties": False,
    "required": ["draft_ready", "submitted", "portal_url", "screenshot", "reason"],
    "properties": {
        "draft_ready": {"type": "boolean"}, "submitted": {"const": False},
        "portal_url": {"type": "string", "pattern": "^https://"},
        "screenshot": {"enum": ["draft.png", None]},
        "reason": {"enum": ["portal_mapping_required", "manual_navigation_required",
                            "manual_form_required", "manual_fields_required", "review_required"]},
    },
}


def check_inputs(base, facts, profile):
    require_dry_run()
    validate(facts, FACTS)
    validate(profile, PROFILE)
    if not re.sub(r"<!--.*?-->", "", base, flags=re.S).strip():
        raise ValueError("A reviewed base resume is required")
    ids = [fact["id"] for fact in facts["resume_bullets"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate approved fact id")
    fields = profile["fields"]
    for key, value in fields.items():
        if key.endswith("_date"):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("Profile dates must use YYYY-MM-DD")
            date.fromisoformat(value)
    start, end = fields.get("start_date"), fields.get("end_date")
    if start and end and start > end:
        raise ValueError("Profile start date is after end date")
    for key in ("work_authorized_us", "requires_sponsorship_now", "requires_sponsorship_future"):
        if key in fields and fields[key].strip().lower() not in {"yes", "no"}:
            raise ValueError("Work authorization and sponsorship values require yes/no")
    if (fields.get("work_authorized_us", "").strip().lower() == "no" and
            fields.get("requires_sponsorship_now", "").strip().lower() == "no"):
        raise ValueError("Review current authorization and sponsorship answers")


def verify(job, base, facts, patch, markdown, result, directory):
    require_dry_run()
    validate(result, DRAFT)
    if markdown != apply_patch(base, patch, facts) or result["portal_url"] != job.url:
        raise ValueError("Resume or portal mismatch")
    if result["draft_ready"] != (result["reason"] == "review_required"):
        raise ValueError("Inconsistent draft result")
    screenshot = result["screenshot"]
    if result["draft_ready"] and not screenshot:
        raise ValueError("Draft is missing its screenshot")
    if screenshot and not (directory / screenshot).is_file():
        raise ValueError("Screenshot is missing")
    if not (directory / "resume.pdf").read_bytes().startswith(b"%PDF-"):
        raise ValueError("Resume PDF is invalid")
    return {
        "job_title": job.title, "company": job.company, **result,
        "diff_summary": {op: sum(item["op"] == op for item in patch["operations"])
                         for op in ("replace", "reorder")},
        "artifact_path": f"{job.job_hash}/resume.pdf",
        "screenshot": f"{job.job_hash}/{screenshot}" if screenshot else None,
    }
