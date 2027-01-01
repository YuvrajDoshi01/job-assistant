import csv
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from html import unescape
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from defusedxml import ElementTree

ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{}/postings?country=us&limit=100",
}
DIRECTORY_BATCHES = {"ashby": 8, "lever": 4, "smartrecruiters": 4}
GREENHOUSE_SHARDS = 4
GREENHOUSE_WORKERS = 12
GREENHOUSE_REQUESTS_PER_SECOND = 15
GREENHOUSE_SCAN_SECONDS = 320
BOARD_JOBS = {
    "app.ripplematch.com": r"/v2/public/job/[A-Za-z0-9-]+",
    "wellfound.com": r"/jobs/\d+(?:-[^/]+)?",
    "www.wellfound.com": r"/jobs/\d+(?:-[^/]+)?",
}
US_CITIES = re.compile(
    r"\b(?:NYC|New York City|New York|San Francisco|Bay Area|Seattle|Chicago|Boston|"
    r"Austin|Los Angeles|San Jose|Mountain View|Palo Alto|Menlo Park|Sunnyvale|"
    r"Santa Clara|Cupertino|Redwood City|San Mateo|San Diego|Sacramento|Denver|"
    r"Boulder|Salt Lake City|Atlanta|Dallas|Houston|Plano|Raleigh|Chapel Hill|"
    r"Research Triangle|Charlotte|Pittsburgh|Philadelphia|Baltimore|Washington,?\s*D\.?C\.?|"
    r"Arlington|McLean|Jersey City|Hoboken|Stamford|Greenwich|Minneapolis|Detroit|"
    r"Ann Arbor|Madison|Columbus|Indianapolis|Nashville|Miami|Tampa|Orlando|Phoenix|"
    r"Scottsdale|Tempe|Portland|Provo|Omaha|St\.?\s*Louis|Kansas City|Las Vegas|"
    r"Wilmington|Beaverton|Bethesda|Bellevue|Redmond|Kirkland|Culver City|Irvine|"
    r"Santa Monica|Burbank|Oakland|Berkeley|Emeryville|Pleasanton|Fremont|SF|LA|DC)\b",
    re.I,
)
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
FOREIGN_COUNTRY = re.compile(
    r"\b(?:Canada|United Kingdom|UK|Great Britain|England|Scotland|Ireland|France|Germany|"
    r"Netherlands|Switzerland|Sweden|Norway|Denmark|Finland|Belgium|Austria|Spain|Portugal|"
    r"Italy|Poland|Czech(?:ia| Republic)?|Romania|Hungary|Greece|Ukraine|Israel|India|China|"
    r"Hong Kong|Taiwan|Japan|South Korea|Korea|Singapore|Vietnam|Thailand|Malaysia|Indonesia|"
    r"Philippines|Australia|New Zealand|Brazil|Mexico|Argentina|Colombia|Chile|Peru|South Africa|"
    r"Nigeria|Egypt|UAE|United Arab Emirates|Saudi Arabia|Turkey|Russia)\b",
    re.I,
)
FOREIGN_CITY_CODE = re.compile(
    r"\b(?:Toronto|Vancouver|Montreal|Montréal|Ottawa|Waterloo|Calgary|Edmonton|Victoria),\s*CA\b|"
    r"\b(?:Berlin|Munich|München|Hamburg|Frankfurt|Cologne|Köln|Stuttgart|Düsseldorf),\s*DE\b|"
    r"\b(?:Bangalore|Bengaluru|Hyderabad|Mumbai|Pune|Chennai|Noida|Gurgaon|Gurugram|Delhi|Kolkata),\s*IN\b|"
    r"\b(?:Bogot[aá]|Medell[ií]n),\s*CO\b|\bJakarta,\s*ID\b",
    re.I,
)


def is_us_location(location, us_remote=False):
    for raw in location.split(";"):
        item = raw.strip()
        if not item:
            continue
        if us_remote and item.lower() in {"remote", "remote - us"}:
            return True
        explicit_us = bool(US.search(item))
        if not explicit_us and (FOREIGN_COUNTRY.search(item) or FOREIGN_CITY_CODE.search(item)):
            continue
        if explicit_us or US_STATE.search(item) or US_CITIES.search(item):
            return True
    return False
SUMMER = re.compile(r"\b(?:summer[\s,-]+(?:of\s+)?2027|2027[\s,-]+summer)\b", re.I)
COOP = re.compile(r"\bco[\s\-\u2010-\u2014]?op\b", re.I)
INTERN = re.compile(r"\bintern(?:ship)?s?\b", re.I)
    # Check non-US countries before applying overlapping two-letter US state codes.
SEASON_SEPARATOR = r"[\s,/\-\u2010-\u2014]+"
YEAR = r"(?:20\d{2}|['’]\d{2})"
SEASON_NAME = r"(?:summer|fall|autumn)"
TERM = re.compile(
    rf"\b({SEASON_NAME}){SEASON_SEPARATOR}(?:of\s+)?"
    rf"(?:{COOP.pattern}{SEASON_SEPARATOR})?({YEAR})\b|"
    rf"(?<!\w)({YEAR}){SEASON_SEPARATOR}({SEASON_NAME})\b", re.I,
)
FALL_2027 = "Fall 2027"
SUMMER_2027 = "Summer 2027"
CORE = re.compile(
    r"\b(?:software (?:engineer(?:ing)?|developer|development)|SWE|"
    r"(?:quant|quantitative) (?:research(?:er)?|dev(?:eloper|elopment)?|engineer(?:ing)?))\b",
    re.I,
)
ADJACENT = re.compile(
    r"\b(?:quant(?:itative)?|algorithmic trading|systematic trading|trading analyst|"
    r"trader|trading|financial engineering|market microstructure)\b", re.I
)
AI_ML = re.compile(
    r"\b(?:(?:AI|ML|machine learning|artificial intelligence|deep learning|NLP|computer vision)\s+"
    r"(?:engineer(?:ing)?|research(?:er)?|scientist|intern(?:ship)?)|applied scientist)\b", re.I
)
RISK = re.compile(
    r"\b(?:credit|market|model|financial|liquidity|enterprise) risk\b|"
    r"\brisk (?:analytics|analyst|modeling|quant|management|intern)\b", re.I
)
AMBIGUOUS_ROLE = re.compile(
    r"\b(?:engineering|engineer|technology|technical|research|data science|analytics|"
    r"AI|ML|machine learning)\s+(?:intern(?:ship)?|co[\s-]?op)\b", re.I
)
OTHER_ENGINEERING = re.compile(
    r"\b(?:mechanical|civil|structural|chemical|manufacturing|industrial|electrical)\s+engineer", re.I
)
GREENHOUSE_DETAIL = re.compile(r"/([A-Za-z0-9_-]+)/jobs/([0-9]+)/?")
GREENHOUSE_DETAIL_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
MAX_DESCRIPTION_LOOKUPS = 12
DESCRIPTION_LOOKUP_WINDOW_SEC = 30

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
    season: str = SUMMER_2027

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
    if not isinstance(markup, str) or not markup:
        return []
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


def terms(text):
    return {
        ("fall" if name.lower() == "autumn" else name.lower(),
         "20" + year[-2:] if len(year) == 3 else year)
        for match in TERM.finditer(text)
        for name, year in [(match[1] or match[4], match[2] or match[3])]
    }


def title_category(title):
    if CORE.search(title):
        return "quant_core" if re.search(r"\bquant(?:itative)?\b", title, re.I) else "software"
    if ADJACENT.search(title) or RISK.search(title):
        return "quant_adjacent"
    if AI_ML.search(title):
        return "software"
    return None


def ambiguous_role(title):
    return bool(AMBIGUOUS_ROLE.search(title) and not OTHER_ENGINEERING.search(title))


def description_category(markup):
    # Prefer responsibilities and qualifications. Some ATS posts have no recognized headings.
    evidence = compact(markup) or " ".join(lines(markup))
    if ADJACENT.search(evidence) or RISK.search(evidence):
        return "quant_adjacent"
    if CORE.search(evidence) or AI_ML.search(evidence) or re.search(
        r"\b(?:machine learning models|ML models|train(?:ing)? (?:AI|ML) models|"
        r"infrastructure engineering|develop (?:production )?software)\b", evidence, re.I
    ):
        return "software"
    return None


def greenhouse_description(url, timeout):
    parsed = urlsplit(url)
    match = GREENHOUSE_DETAIL.fullmatch(parsed.path)
    if (parsed.scheme != "https" or parsed.hostname not in GREENHOUSE_DETAIL_HOSTS
            or parsed.username or parsed.password or not match):
        return None
    board, job_id = match.groups()
    detail = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}"
    response = fetch_feed(detail, timeout, {"type": "greenhouse", "board": board})
    return response.json().get("content", "")


def make_job(title, company, location, url, markup, posted_at=None, listing_season="", *,
             us_remote=False, season=""):
    if not isinstance(title, str) or not isinstance(company, str) or not isinstance(url, str):
        return None
    markup = markup if isinstance(markup, str) else ""
    location = location.strip() if isinstance(location, str) else ""
    if not location:
        return None
    coop = COOP.search(title)
    if not (coop or INTERN.search(title)):
        return None
    category = title_category(title)
    if category is None and markup and ambiguous_role(title):
        category = description_category(markup)
    if category is None:
        return None
    if not is_us_location(location, us_remote=us_remote):
        return None
    title_terms = terms(title)
    job_terms = title_terms or terms(listing_season or season) or terms(" ".join(lines(markup)))
    if ("fall", "2027") in job_terms and not any(
        name == "fall" and year != "2027" for name, year in title_terms
    ):
        job_season = FALL_2027
        if ("fall", "2027") not in title_terms:
            title += f" ({FALL_2027})"
        identity_title = title
    elif ("summer", "2027") in job_terms and not any(
        name == "summer" and year != "2027" for name, year in title_terms
    ):
        job_season = SUMMER_2027
        identity_title = SUMMER.sub("", title)
    else:
        return None
    url = canonical_url(url)
    identity = "|".join(
        " ".join(re.findall(r"\w+", value.lower()))
        for value in (company, identity_title, location)
    )
    return Job(title, company, location, url, compact(markup), 1 if category == "quant_adjacent" else 0,
               digest(identity), digest(url), posting_date(posted_at), job_season)


def directory_boards(text, run_number, batches, *, greenhouse_shards=0, greenhouse_batch_number=None):
    boards = {kind: {} for kind in batches}
    if greenhouse_shards:
        boards["greenhouse"] = {}
    for row in csv.DictReader(text.splitlines()):
        kind, slug = row["ats"], row["slug"]
        if kind in boards and re.fullmatch(r"[A-Za-z0-9_-]+", slug):
            # Some boards use mixed-case IDs.
            boards[kind][slug.lower()] = (slug, row["company_name"] or slug)
    if not any(boards.values()):
        raise ValueError("Empty ATS directory")
    for kind, batch_size in batches.items():
        ordered = sorted(boards[kind])
        if not ordered:
            continue
        start = (run_number - 1) * batch_size
        for offset in range(min(len(ordered), batch_size)):
            slug, company = boards[kind][ordered[(start + offset) % len(ordered)]]
            yield {"type": kind, "company": company, "board": slug, "timeout": 5}
    if greenhouse_shards:
        slot = ((greenhouse_batch_number or run_number) - 1) % greenhouse_shards
        greenhouse = boards["greenhouse"]
        for key in sorted(greenhouse)[slot::greenhouse_shards]:
            slug, company = greenhouse[key]
            yield {"type": "greenhouse", "company": company, "board": slug, "timeout": 5}


def board_alert_records(listings):
    if not isinstance(listings, list) or len(listings) > 20:
        raise ValueError("Supply a JSON array with at most 20 job alerts")
    for item in listings:
        url = urlsplit(canonical_url(item["apply_url"]))
        pattern = BOARD_JOBS.get(url.hostname)
        if not pattern or not re.fullmatch(pattern, url.path):
            raise ValueError("Use a public RippleMatch or Wellfound job link")
        host = "wellfound.com" if url.hostname == "www.wellfound.com" else url.hostname
        public_url = urlunsplit(("https", host, url.path, "", ""))
        yield (item["title"], item["company"], item["location"], public_url,
               item.get("description", ""), item.get("posted_at"))


TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
LOGGER = logging.getLogger(__name__)


def feed_label(feed):
    kind = re.sub(r"[^a-zA-Z0-9_-]", "", str(feed.get("type", "unknown")))[:40]
    if feed.get("board"):
        board = re.sub(r"[^a-zA-Z0-9_-]", "", str(feed["board"]))[:80]
        return f"{kind}/{board}"
    try:
        host = urlsplit(feed.get("url", "")).hostname or "unknown"
    except ValueError:
        host = "unknown"
    return f"{kind}/{re.sub(r'[^a-zA-Z0-9.-]', '', host)[:100]}"


def error_label(error):
    response = getattr(error, "response", None)
    return f"HTTP {response.status_code}" if response is not None else type(error).__name__


def fetch_feed(url, timeout, feed):
    pace = feed.get("_pace")
    attempts = 2 if pace else 4
    for attempt in range(attempts):
        if pace:
            pace.reserve()
        try:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            response = error.response
            transient = (
                response.status_code in TRANSIENT_HTTP if response is not None
                else isinstance(error, (requests.Timeout, requests.ConnectionError))
                and not isinstance(error, requests.exceptions.SSLError)
            )
            if not transient:
                raise
            delay = 2 ** attempt
            if response is not None and response.headers.get("Retry-After"):
                hint = response.headers["Retry-After"].strip()
                try:
                    if hint.isascii() and hint.isdigit():
                        wait = int(hint)
                    else:
                        when = parsedate_to_datetime(hint)
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        wait = (when - datetime.now(timezone.utc)).total_seconds()
                    delay = max(delay, wait)
                except (ValueError, TypeError, OverflowError):
                    pass
            limited = response is not None and response.status_code == 429
            if pace and limited:
                pace.backoff(delay)
            if delay > 30 or attempt + 1 == attempts:
                raise
            LOGGER.warning("%s: %s; retry %d/%d in %.1fs", feed_label(feed), error_label(error),
                           attempt + 1, attempts - 1, delay)
            if response is not None:
                response.close()
            if not (pace and limited):
                time.sleep(delay)


def in_eastern_window(published, now, eastern):
    if not published:
        return True
    instant = datetime.fromisoformat(published)
    if instant > now:
        return False
    now_eastern = now.astimezone(eastern)
    posted_date = instant.astimezone(eastern).date()
    today = now_eastern.date()
    if posted_date == today:
        return True
    # Allow late-evening postings from the prior day during the first hour after midnight EST
    # so roles published between a batch's last run and midnight aren't dropped.
    return now_eastern.hour < 1 and (today - posted_date).days == 1


def records(feed, *, now=None, eastern=None, posted_today=False):
    kind = feed["type"]
    if kind == "board_alerts":
        yield from board_alert_records(feed["listings"])
        return
    url = ENDPOINTS[kind].format(quote(feed["board"], safe="")) if kind in ENDPOINTS else feed["url"]
    response = fetch_feed(url, feed.get("timeout", 15), feed)
    if kind == "rss":
        for item in ElementTree.fromstring(response.content).findall("./channel/item"):
            yield (item.findtext("title", ""), item.findtext("company", feed.get("company", "")),
                   item.findtext("location", feed.get("location", "")),
                   item.findtext("link", ""), item.findtext("description", ""), item.findtext("pubDate"))
        return
    payload = response.json()
    if kind == "simplify":
        seasons = feed.get("seasons") or [feed["season"]]
        lookups = 0
        lookup_deadline = time.monotonic() + DESCRIPTION_LOOKUP_WINDOW_SEC
        for item in sorted(payload, key=lambda row: posting_date(row.get("date_posted")) or "", reverse=True):
            if not (item.get("active") and item.get("is_visible")):
                continue
            terms_for_item = [term for term in seasons if term in (item.get("terms") or [])]
            if not terms_for_item:
                continue
            title, url = item["title"], item["url"]
            location = "; ".join(str(loc) for loc in (item.get("locations") or []) if isinstance(loc, str) and loc.strip())
            published = posting_date(item.get("date_posted"))
            is_fresh = not (posted_today and now and eastern and not in_eastern_window(published, now, eastern))
            description = ""
            if (is_fresh and lookups < MAX_DESCRIPTION_LOOKUPS and time.monotonic() < lookup_deadline
                    and title_category(title) is None
                    and ambiguous_role(title)
                    and is_us_location(location)
                    and urlsplit(url).hostname in GREENHOUSE_DETAIL_HOSTS
                    and GREENHOUSE_DETAIL.fullmatch(urlsplit(url).path)):
                lookups += 1
                try:
                    description = greenhouse_description(url, min(feed.get("timeout", 15), 5)) or ""
                except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
                    LOGGER.warning("%s: ATS description unavailable (%s)", feed_label(feed), error_label(error))
            for term in terms_for_item:
                yield (title, item["company_name"], location, url, description, item.get("date_posted"), term)
    elif kind == "greenhouse":
        for item in payload["jobs"]:
            if "internal_job_id" in item and item["internal_job_id"] is None:
                continue
            raw_location = item.get("location")
            location = raw_location.get("name") if isinstance(raw_location, dict) else ""
            yield (item.get("title"), feed["company"], location or "", item.get("absolute_url"),
                   item.get("content") or "", item.get("first_published"))
    elif kind == "lever":
        for item in payload:
            base_desc = item.get("description") or ""
            sections = item.get("lists") if isinstance(item.get("lists"), list) else []
            jd = base_desc + "".join(
                f"<h3>{section['text']}</h3>{section.get('content') or ''}"
                for section in sections if isinstance(section, dict) and section.get("text")
            )
            categories = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            raw_locations = [categories.get("location"), *(categories.get("allLocations") or [])]
            location = "; ".join(dict.fromkeys(
                loc.strip() for loc in raw_locations if isinstance(loc, str) and loc.strip()
            ))
            posted_at = posting_date(item.get("createdAt")) or posting_date(item.get("publishedAt"))
            yield item.get("text"), feed["company"], location, item.get("applyUrl"), jd, posted_at
    elif kind == "ashby":
        for item in payload["jobs"]:
            if item.get("isListed", True):
                raw_locations = []
                for entry in [item, *(item.get("secondaryLocations") or [])]:
                    if not isinstance(entry, dict):
                        continue
                    postal = (entry.get("address") or {}).get("postalAddress") if isinstance(entry.get("address"), dict) else {}
                    country = postal.get("addressCountry") if isinstance(postal, dict) else None
                    parts = [p.strip() for p in (entry.get("location"), country) if isinstance(p, str) and p.strip()]
                    if parts:
                        raw_locations.append(", ".join(parts))
                location = "; ".join(dict.fromkeys(raw_locations))
                yield (item.get("title"), feed["company"], location, item.get("applyUrl"),
                       item.get("descriptionHtml") or "", item.get("publishedAt"))
    elif kind == "smartrecruiters":
        looked_up = 0
        for item in payload["content"]:
            title = item.get("name") or ""
            if not (INTERN.search(title) or COOP.search(title)):
                continue
            if title_category(title) is None and not ambiguous_role(title):
                continue
            location = item.get("location") if isinstance(item.get("location"), dict) else {}
            if (location.get("country") or "").lower() != "us":
                continue
            if posted_today and now and eastern:
                published = posting_date(item.get("releasedDate"))
                if not in_eastern_window(published, now, eastern):
                    continue
            if looked_up == 4:
                break
            looked_up += 1
            detail = url.split("?", 1)[0] + "/" + quote(str(item["id"]), safe="")
            try:
                job = fetch_feed(detail, feed.get("timeout", 15), feed).json()
            except requests.HTTPError as error:
                if error.response is not None and error.response.status_code in {404, 410}:
                    continue
                raise
            ad = job.get("jobAd") if isinstance(job.get("jobAd"), dict) else {}
            sections = ad.get("sections") if isinstance(ad.get("sections"), dict) else {}
            description = "".join(
                f"<h2>{section}</h2><div>" + ((sections.get(key) or {}).get("text") or "") + "</div>"
                for key, section in (("jobDescription", "Responsibilities"),
                                     ("qualifications", "Qualifications"))
                if isinstance(sections.get(key), dict) or sections.get(key) is None
            )
            if job.get("applyUrl"):
                where = ", ".join(p for p in (location.get("city"), location.get("region"), "USA")
                                  if isinstance(p, str) and p.strip())
                yield title, feed["company"], where, job["applyUrl"], description, item.get("releasedDate")
    elif kind == "curated":
        for item in payload:
            yield item["title"], item["company"], item["location"], item["apply_url"], item.get("description", ""), item.get("posted_at")
    else:
        raise ValueError("Unknown feed type")


class GreenhouseDeferred(Exception):
    pass


class GreenhousePacer:
    def __init__(self, deadline):
        self.deadline = deadline
        self.requests_per_second = int(os.getenv("GREENHOUSE_REQUESTS_PER_SECOND") or
                                       GREENHOUSE_REQUESTS_PER_SECOND)
        if not 1 <= self.requests_per_second <= GREENHOUSE_REQUESTS_PER_SECOND:
            raise ValueError("GREENHOUSE_REQUESTS_PER_SECOND must be between 1 and 15")
        self.rate_limits = 0
        self.next_request = 0
        self.lock = Lock()
        self.stopped = False

    def reserve(self):
        while True:
            with self.lock:
                now = time.monotonic()
                if self.stopped or max(now, self.next_request) + 5 > self.deadline:
                    raise GreenhouseDeferred
                delay = self.next_request - now
                if delay <= 0:
                    self.next_request = now + 1 / self.requests_per_second
                    return
            time.sleep(min(delay, 1))

    def backoff(self, delay):
        with self.lock:
            self.rate_limits += 1
            self.requests_per_second = min(self.requests_per_second, 6)
            if delay > 30:
                self.stopped = True
            else:
                self.next_request = max(self.next_request, time.monotonic() + max(delay, 15))


def scan_source(source, now, eastern, posted_today, *, is_directory=False):
    jobs, errors = [], 0
    try:
        try:
            iter_records = records(source, now=now, eastern=eastern, posted_today=posted_today)
        except TypeError:
            # Allow test patches mocking records(source) with a single argument.
            iter_records = records(source)
        for record in iter_records:
            if posted_today:
                published = posting_date(record[5]) if len(record) > 5 else None
                if not in_eastern_window(published, now, eastern):
                    continue
            try:
                job = make_job(*record, us_remote=source.get("us_remote", False),
                               season=source.get("season", ""))
            except (ValueError, TypeError, AttributeError) as error:
                LOGGER.warning("%s: posting skipped (%s)", feed_label(source), error_label(error))
                errors += 1
                continue
            if job:
                jobs.append(job)
    except GreenhouseDeferred:
        return jobs, errors, "deferred"
    except (requests.RequestException, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if is_directory and status in {404, 410}:
            return jobs, errors, "unavailable"
        LOGGER.warning("%s: feed failed (%s)", feed_label(source), error_label(error))
        return jobs, errors + 1, "limited" if status == 429 else "failed"
    return jobs, errors, "succeeded"


def ingest(feeds, seen, limit, *, diagnostics=None):
    jobs, errors = [], 0
    eastern = ZoneInfo("America/New_York")
    now = datetime.now(timezone.utc)
    posted_today = os.environ.get("JOB_POSTED_TODAY") == "true"
    completed = 0
    boards_checked = 0
    boards_failed = 0
    top_level_failures = 0
    if diagnostics is not None:
        diagnostics["feed_sources_succeeded"] = 0
    if limit == 0:
        return jobs, errors
    run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or (now.timestamp() // 900))
    seconds = int(os.environ.get("RUN_TIMEOUT_SEC") or "420")
    deadline = time.monotonic() + min(GREENHOUSE_SCAN_SECONDS, max(0, seconds - 35))
    for feed in feeds:
        is_directory = feed.get("type") in {"greenhouse_directory", "ats_directory"}
        greenhouse = []
        try:
            if is_directory:
                directory = fetch_feed(feed["url"], 15, feed)
                hourly = feed["type"] == "ats_directory"
                batches = DIRECTORY_BATCHES if hourly else {"greenhouse": 64}
                explicit_batch = os.environ.get("GREENHOUSE_BATCH_NUMBER")
                batch_number = int(explicit_batch or run_number)
                directory_run = run_number
                sources = list(directory_boards(
                    directory.text, directory_run, batches,
                    greenhouse_shards=GREENHOUSE_SHARDS if hourly else 0,
                    greenhouse_batch_number=batch_number,
                ))
                if hourly:
                    greenhouse = [source for source in sources if source["type"] == "greenhouse"]
                    sources = [source for source in sources if source["type"] != "greenhouse"]
            else:
                sources = [feed]
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            errors += 1
            top_level_failures += 1
            LOGGER.warning("%s: feed discovery failed (%s)", feed_label(feed), error_label(error))
            continue

        throttled = set()
        for source in sources:
            if source.get("type") in throttled:
                continue
            found, failures, outcome = scan_source(source, now, eastern, posted_today,
                                                   is_directory=is_directory)
            jobs.extend(found)
            errors += failures
            completed += outcome == "succeeded"
            if is_directory and outcome != "deferred":
                boards_checked += 1
                boards_failed += outcome in {"failed", "limited"}
            elif not is_directory and outcome in {"failed", "limited"}:
                top_level_failures += 1
            if is_directory and outcome == "limited":
                throttled.add(source["type"])

        if greenhouse:
            pace = GreenhousePacer(deadline)
            stats = {"scheduled": len(greenhouse), "succeeded": 0, "unavailable": 0,
                     "failed": 0, "deferred": 0}

            def scan_board(source):
                return scan_source({**source, "_pace": pace}, now, eastern, posted_today, is_directory=True)

            with ThreadPoolExecutor(max_workers=GREENHOUSE_WORKERS) as pool:
                for found, failures, outcome in pool.map(scan_board, greenhouse):
                    jobs.extend(found)
                    errors += failures
                    completed += outcome == "succeeded"
                    if outcome != "deferred":
                        boards_checked += 1
                        boards_failed += outcome in {"failed", "limited"}
                    stats["failed" if outcome == "limited" else outcome] += 1
            if stats["deferred"]:
                LOGGER.warning("Greenhouse batch deferred %d board(s) after a rate limit or time budget",
                               stats["deferred"])
            if diagnostics is not None:
                diagnostics["greenhouse_batch"] = {
                    "number": (batch_number - 1) % GREENHOUSE_SHARDS + 1,
                    "total_batches": GREENHOUSE_SHARDS, **stats,
                    "rate_limits": pace.rate_limits, "final_requests_per_second": pace.requests_per_second,
                }
    if diagnostics is not None:
        diagnostics["feed_sources_succeeded"] = completed
        diagnostics["boards_checked"] = boards_checked
        diagnostics["boards_failed"] = boards_failed
        diagnostics["top_level_failures"] = top_level_failures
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
        if job.url_hash in urls:
            continue
        selected.append(job)
        urls.add(job.url_hash)
        hashes.add(job.job_hash)
        if len(selected) == limit:
            break
    return selected
