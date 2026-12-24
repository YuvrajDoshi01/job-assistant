import csv
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
from html import unescape
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from defusedxml import ElementTree

ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}
GREENHOUSE_BATCH_SIZE = 64
US_CITIES = re.compile(r"\b(?:NYC|New York City|San Francisco|Seattle|Chicago|Boston)\b|^SF$", re.I)
TRACKING = {"source", "ref", "referrer", "gh_src", "lever-source", "fbclid", "gclid"}
STATES = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|"
    "Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|"
    "Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|"
    "New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|"
    "Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|"
    "Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming"
)
STATE_CODES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
    "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).replace(" ", "|")
US = re.compile(r"\b(?:United States|USA|U\.S\.?|US|Washington,?\s*D\.?C\.?)\b", re.I)
US_STATE = re.compile(rf"(?:,\s*|\s-\s)(?:(?i:{STATES})|{STATE_CODES})\b")
SUMMER = re.compile(r"\b(?:summer[\s,-]+(?:of\s+)?2027|2027[\s,-]+summer)\b", re.I)
INTERN = re.compile(r"\b(?:internships?|interns?|co[- ]?op)\b", re.I)
CORE = re.compile(
    r"\b(?:software (?:engineer(?:ing)?|developer|development)|SWE|"
    r"(?:quant|quantitative) (?:research(?:er)?|dev(?:eloper|elopment)?|engineer(?:ing)?))\b",
    re.I,
)
ADJACENT = re.compile(
    r"\b(?:quant(?:itative)?|algorithmic trading|systematic trading|trading analyst|"
    r"trader|trading|financial engineering|market microstructure)\b", re.I
)
SECTION = re.compile(
    r"^(?:responsibilities|requirements|qualifications|what you(?:'ll| will) (?:do|bring)|"
    r"what we(?:'re| are) looking for|(?:minimum|preferred|basic|required) qualifications|"
    r"about (?:the role|you)|your (?:role|impact))\s*[:.]?$", re.I
)
BOILERPLATE = re.compile(
    r"^(?:equal (?:employment )?opportunity|accommodations?|privacy(?: policy| notice)?|"
    r"benefits|compensation|about (?:us|the company)|apply now|job alerts?|"
    r"we are an equal opportunity|all qualified applicants)\b", re.I
)


@dataclass(frozen=True)
class Job:
    title: str
    company: str
    location: str
    url: str
    description: str
    priority: int
    job_hash: str
    url_hash: str
    posted_at: str | None = None

    @property
    def is_quant(self):
        return bool(re.search(r"\bquant(?:itative)?\b", self.title, re.I) or self.priority == 1)


def canonical_url(value):
    url = urlsplit(value.strip())
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Application URL must be HTTPS")
    if url.port not in (443, None):
        raise ValueError("Nonstandard application URL port")
    query = sorted((k, v) for k, v in parse_qsl(url.query) if
                   not k.lower().startswith("utm_") and k.lower() not in TRACKING)
    host = url.hostname.lower()
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        host = "job-boards.greenhouse.io"
    return urlunsplit(("https", host, url.path.rstrip("/") or "/", urlencode(query), ""))


def lines(markup):
    soup = BeautifulSoup(unescape(markup) if "&lt;" in markup and "<" not in markup
                         else markup, "html.parser")
    for element in soup.select("nav, footer, header, script, style, button"):
        element.decompose()
    for element in soup.select("p, li, div, br, h1, h2, h3, h4, h5, h6"):
        element.insert_after("\n")
    return [" ".join(line.split()) for line in soup.get_text().splitlines() if line.strip()]


def compact(markup):
    selected = []
    active = False
    for line in lines(markup):
        if SECTION.fullmatch(line):
            active = True
        elif BOILERPLATE.match(line):
            active = False
        elif active:
            selected.append(line)
    return "\n".join(selected)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def posting_date(value):
    if not value or not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            timestamp = value / 1000 if value > 100_000_000_000 else value
            date = datetime.fromtimestamp(timestamp, timezone.utc)
        else:
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def make_job(title, company, location, url, markup, posted_at=None, *, us_remote=False, season=""):
    role = CORE.search(title)
    if not INTERN.search(title) or not (role or ADJACENT.search(title)):
        return None
    if not (US.search(location) or US_STATE.search(location) or any(
            US_CITIES.search(item.strip()) for item in location.split(";")) or
            (us_remote and location.strip().lower() in {"remote", "remote - us"})):
        return None
    if re.search(r"\b(?:summer[\s,-]+(?:of\s+)?20(?!27)\d\d|20(?!27)\d\d[\s,-]+summer)\b",
                 title, re.I):
        return None
    if not SUMMER.search(f"{title}\n{season}\n" + "\n".join(lines(markup))):
        return None
    url = canonical_url(url)
    identity_title = SUMMER.sub("", title)
    identity = "|".join(
        " ".join(re.findall(r"\w+", value.lower()))
        for value in (company, identity_title, location)
    )
    return Job(title, company, location, url, compact(markup), 0 if role else 1,
               digest(identity), digest(url), posting_date(posted_at))


def greenhouse_boards(text, run_number):
    boards = {}
    for row in csv.DictReader(text.splitlines()):
        if row["ats"] != "greenhouse" or not re.fullmatch(r"[A-Za-z0-9_-]+", row["slug"]):
            continue
        slug = row["slug"].lower()
        boards[slug] = row["company_name"] or slug
    ordered = sorted(boards)
    if not ordered:
        raise ValueError("Empty Greenhouse directory")
    start = (run_number - 1) * GREENHOUSE_BATCH_SIZE
    size = min(len(ordered), GREENHOUSE_BATCH_SIZE)
    for offset in range(size):
        slug = ordered[(start + offset) % len(ordered)]
        yield {"type": "greenhouse", "company": boards[slug], "board": slug, "timeout": 5}


def records(feed):
    kind = feed["type"]
    url = ENDPOINTS[kind].format(quote(feed["board"], safe="")) if kind in ENDPOINTS else feed["url"]
    response = requests.get(url, timeout=feed.get("timeout", 15))
    response.raise_for_status()
    if kind == "rss":
        for item in ElementTree.fromstring(response.content).findall("./channel/item"):
            yield (item.findtext("title", ""), item.findtext("company", feed.get("company", "")),
                   item.findtext("location", feed.get("location", "")),
                   item.findtext("link", ""), item.findtext("description", ""), item.findtext("pubDate"))
        return
    payload = response.json()
    if kind == "simplify":
        for item in payload:
            if (item.get("active") and item.get("is_visible") and
                    feed["season"] in (item.get("terms") or [])):
                yield (item["title"], item["company_name"], "; ".join(item["locations"]),
                       item["url"], "", item.get("date_posted"))
    elif kind == "greenhouse":
        for item in payload["jobs"]:
            yield item["title"], feed["company"], item["location"]["name"], item["absolute_url"], item.get("content", ""), item.get("first_published")
    elif kind == "lever":
        for item in payload:
            jd = item.get("description", "") + "".join(
                "<h3>" + section["text"] + "</h3>" + section["content"]
                for section in item.get("lists", []) if section.get("text")
            )
            yield item["text"], feed["company"], item["categories"].get("location", ""), item["applyUrl"], jd, item.get("publishedAt")
    elif kind == "ashby":
        for item in payload["jobs"]:
            if item.get("isListed", True):
                yield item["title"], feed["company"], item["location"], item["applyUrl"], item.get("descriptionHtml", ""), item.get("publishedAt")
    elif kind == "curated":
        for item in payload:
            yield item["title"], item["company"], item["location"], item["apply_url"], item.get("description", ""), item.get("posted_at")
    else:
        raise ValueError("Unknown feed type")


def ingest(feeds, seen, limit):
    jobs, errors = [], 0
    if limit == 0:
        return jobs, errors
    for feed in feeds:
        try:
            if feed.get("type") == "greenhouse_directory":
                directory = requests.get(feed["url"], timeout=15)
                directory.raise_for_status()
                run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or
                                 (datetime.now(timezone.utc).timestamp() // 900))
                sources = greenhouse_boards(directory.text, run_number)
            else:
                sources = [feed]
            for source in sources:
                try:
                    for record in records(source):
                        try:
                            job = make_job(*record, us_remote=source.get("us_remote", False),
                                           season=source.get("season", ""))
                        except (ValueError, TypeError, AttributeError):
                            errors += 1
                            continue
                        if job:
                            jobs.append(job)
                except requests.HTTPError as error:
                    if feed.get("type") != "greenhouse_directory":
                        raise
                    if error.response.status_code not in {404, 410}:
                        errors += 1
                    if error.response.status_code == 429:
                        break
                except requests.RequestException:
                    if feed.get("type") != "greenhouse_directory":
                        raise
                    errors += 1
        except (requests.RequestException, ValueError, KeyError, TypeError, ElementTree.ParseError):
            errors += 1
    return select_new(jobs, seen, limit), errors


def select_new(jobs, seen, limit):
    if limit == 0:
        return []
    selected = []
    urls = {value["url_hash"] for value in seen.values()
            if value["status"] in {"draft_ready", "skipped", "reviewed", "submitted"}}
    hashes = {key for key, value in seen.items()
              if value["status"] in {"draft_ready", "skipped", "reviewed", "submitted"}}
    candidates = sorted(jobs, key=lambda item: (not item.description, item.company.casefold(), item.title, item.url))
    candidates.sort(key=lambda item: item.posted_at or "", reverse=True)
    for job in candidates:
        if job.url_hash in urls or job.job_hash in hashes:
            continue
        selected.append(job)
        urls.add(job.url_hash)
        hashes.add(job.job_hash)
        if len(selected) == limit:
            break
    return selected
