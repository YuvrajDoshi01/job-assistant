import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def private_path(relative):
    path = ROOT / relative
    local = path.with_suffix(".local" + path.suffix)
    return local if local.is_file() else path


def require_dry_run():
    if os.environ.get("DRY_RUN_SUBMIT") != "true":
        raise ValueError("DRY_RUN_SUBMIT must be true")


def cap(name, maximum):
    value = int(os.environ.get(name) or maximum)
    if not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return value
