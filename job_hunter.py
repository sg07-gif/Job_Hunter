"""
Germany Java Job Hunter Bot
Sources : LinkedIn (public guest API), StepStone, Xing (via Playwright), Arbeitsagentur (optional)
AI      : Groq skill matching
Notify  : Telegram (grouped) + Gmail + optional Notion database
Schedule: once every 24 hours (daily at CONFIG["RUN_AT"])
"""

import sys
import io
import base64
import random
import json
import os
import re
import time
import smtplib
import logging
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
import schedule
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from config import CONFIG

try:
    from notion_client import Client as NotionClient
except ImportError:
    NotionClient = None

# Fix Windows console encoding
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("job_hunter.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)

SEEN_FILE = "seen_jobs.json"
MAX_PER_SEARCH = CONFIG.get("MAX_PER_SEARCH", 25)
MAX_JOBS_PER_RUN = CONFIG.get("MAX_JOBS_PER_RUN", 60)  # caps Groq calls per day

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

JAVA_TITLE_KEYWORDS = [
    "java", "spring boot", "spring", "backend developer", "backend-entwickler",
    "software engineer", "full stack", "fullstack", "full-stack", "entwickler",
    "angular", "typescript", "software developer", "softwareentwickler",
]


# ---------------------------------------------------------------- helpers

def is_java_job(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in JAVA_TITLE_KEYWORDS)


def clean_url(url: str) -> str:
    """Strip query/fragment so the same job always has the same key."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def make_job(title, company, location, url, source) -> dict:
    return {
        "title": title.strip(),
        "company": (company or "N/A").strip(),
        "location": (location or "N/A").strip(),
        "url": clean_url(url),
        "source": source,
        "date": now_str(),
    }


def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen: set):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=0)


def accept_cookies(page):
    """Click away cookie banners (StepStone/Xing). Playwright locators pierce shadow DOM."""
    for label in ["Alle akzeptieren", "Alles akzeptieren", "Accept all", "Akzeptieren", "Accept"]:
        try:
            btn = page.get_by_role("button", name=label)
            if btn.count():
                btn.first.click(timeout=2000)
                page.wait_for_timeout(800)
                return
        except Exception:
            pass


def text_of(el) -> str:
    return el.get_text(" ", strip=True) if el else ""


# ---------------------------------------------------------------- scrapers

# ---- LinkedIn request pacing ------------------------------------------------
# LinkedIn answers 429 ("too many requests") when one IP asks too fast.
# All LinkedIn calls go through linkedin_get(): it spaces requests out, waits and
# retries on 429, and gives up on LinkedIn for the rest of the run if it stays blocked
# (the jobs are not lost - they are picked up by the next hourly run).
_li_last_call = 0.0
_li_blocked = False


def linkedin_get(url: str):
    global _li_last_call, _li_blocked
    if _li_blocked:
        return None
    for wait in (0, 30, 60):  # first try, then two retries with growing pauses
        if wait:
            log.warning(f"LinkedIn rate-limited (429) - waiting {wait}s before retrying")
            time.sleep(wait)
        gap = CONFIG.get("LINKEDIN_DELAY", 3) + random.uniform(0, 2)
        since = time.time() - _li_last_call
        if since < gap:
            time.sleep(gap - since)
        _li_last_call = time.time()
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 429:
            return r
    _li_blocked = True
    log.warning("LinkedIn still rate-limited - skipping LinkedIn for the rest of this run")
    return None


def scrape_linkedin(keyword: str, location: str = "Germany", seen: set = None,
                    max_pages: int = None) -> list:
    """LinkedIn public guest endpoint - no login/cookie needed. f_TPR=r86400 = last 24h.

    Results are newest first. The endpoint returns ~10 jobs per page, so we step
    `start` by however many cards came back (stepping by 25 skipped jobs 11-25).
    We keep paging until a whole page is already in `seen` - everything older was
    handled by an earlier run - or until max_pages.
    """
    seen = seen or set()
    max_pages = max_pages or CONFIG.get("LINKEDIN_MAX_PAGES", 5)
    jobs, start = [], 0
    for _ in range(max_pages):
        url = (
            "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
            f"?keywords={quote(keyword)}&location={quote(location)}"
            f"&f_TPR=r86400&sortBy=DD&start={start}"
        )
        try:
            r = linkedin_get(url)
            if r is None:
                break
            soup = BeautifulSoup(r.text, "html.parser")
            cards = soup.select("div.base-card")
            if not cards:
                break
            page_urls = []
            for card in cards:
                title = text_of(card.select_one("h3.base-search-card__title"))
                link = card.select_one("a.base-card__full-link")
                if not link:
                    continue
                page_urls.append(clean_url(link["href"]))
                if title and is_java_job(title):
                    jobs.append(make_job(
                        title,
                        text_of(card.select_one("h4.base-search-card__subtitle")),
                        text_of(card.select_one("span.job-search-card__location")) or location,
                        link["href"],
                        "LinkedIn",
                    ))
            start += len(cards)
            if page_urls and all(u in seen for u in page_urls):
                break  # reached jobs we already processed in an earlier run
        except Exception as e:
            log.error(f"LinkedIn scrape failed: {e}")
            break
    log.info(f"LinkedIn [{keyword}]: {len(jobs)} jobs (checked {start} results)")
    return jobs


def scrape_stepstone(page, keyword: str) -> list:
    """StepStone search page, ag=age_1 = posted in the last 24h."""
    jobs = []
    slug = re.sub(r"[^a-z0-9]+", "-", keyword.lower()).strip("-")
    url = f"https://www.stepstone.de/jobs/{slug}/in-deutschland?ag=age_1&sort=2"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        accept_cookies(page)
        page.wait_for_timeout(4000)
        soup = BeautifulSoup(page.content(), "html.parser")

        for art in soup.select("article")[:MAX_PER_SEARCH]:
            a = (
                art.select_one("[data-at='job-item-title']")
                or art.select_one("a[href*='/stellenangebote--']")
                or art.select_one("h2 a")
            )
            if a and a.name != "a":
                a = a.find_parent("a") or a.find("a")
            if not a or not a.get("href"):
                continue
            title = text_of(a)
            if not title or not is_java_job(title):
                continue
            jobs.append(make_job(
                title,
                text_of(art.select_one("[data-at='job-item-company-name']")),
                text_of(art.select_one("[data-at='job-item-location']")) or "Deutschland",
                urljoin("https://www.stepstone.de", a["href"]),
                "StepStone",
            ))
    except Exception as e:
        log.error(f"StepStone scrape failed: {e}")
    log.info(f"StepStone [{keyword}]: {len(jobs)} jobs")
    return jobs


# ---- job age ------------------------------------------------------------------
# "New" must mean recently POSTED, not just "not seen before" - otherwise a new
# keyword or a site without a date filter (Xing) sends week-old jobs.
_AGE_PATTERNS = [
    (r"gerade|soeben|just now|vor wenigen|moments? ago", 0),
    (r"vor (\d+) ?min|(\d+) ?min(ute)?s? ago", 0),
    (r"vor einer stunde|an hour ago|1 hour ago", 1),
    (r"vor (\d+) ?std|vor (\d+) stunden?|(\d+) hours? ago", "h"),
    (r"\bheute\b|\btoday\b", 0),
    (r"\bgestern\b|\byesterday\b|vor einem tag|a day ago|1 day ago", 24),
    (r"vor (\d+) tag(en)?|(\d+) days? ago", "d"),
    (r"vor einer woche|a week ago|1 week ago|letzte woche", 168),
    (r"vor (\d+) wochen|(\d+) weeks? ago", "w"),
    (r"vor (einem|\d+) monat|months? ago|vor über", 720),
]


def parse_age_hours(text: str):
    """'vor 7 Tagen' -> 168, 'Gestern' -> 24, '3 hours ago' -> 3. None if no age found."""
    t = (text or "").lower()
    for pattern, value in _AGE_PATTERNS:
        m = re.search(pattern, t)
        if not m:
            continue
        if isinstance(value, int):
            return value
        n = int(next(g for g in m.groups() if g and g.isdigit()))
        return n * {"h": 1, "d": 24, "w": 168}[value]
    return None


def date_posted_hours(soup) -> float:
    """Hours since `datePosted` in the page's JSON-LD JobPosting data (StepStone, Xing, ...)."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except Exception:
            continue
        for item in (data if isinstance(data, list) else data.get("@graph", [data])):
            posted = isinstance(item, dict) and item.get("datePosted")
            if posted:
                try:
                    dt = datetime.fromisoformat(str(posted).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
                except ValueError:
                    pass
    return None


def too_old(job: dict) -> bool:
    age = job.get("age_hours")
    return age is not None and age > CONFIG.get("MAX_AGE_HOURS", 24)


XING_JOB_HREF = re.compile(r"/jobs/[a-z0-9-]+-\d+/?$")
XING_NOISE = re.compile(
    r"^(dringend gesucht|letzte chance|neu|new|top[- ]?job|gerade veröffentlicht|"
    r"schnelle bewerbung|easy apply|gespeichert|speichern|merken|"
    r"vor \d+.*|heute|gestern|\d+ (tag|tage|stunden?|wochen?).*|"
    r"vollzeit|teilzeit|festanstellung|remote|hybrid|homeoffice.*|"
    r"[\d.,]+\s*€.*|€.*)$",
    re.IGNORECASE,
)


def scrape_xing(page, keyword: str, location: str = "Deutschland") -> list:
    """Xing job search (JS-rendered). Old seen jobs are filtered by seen_jobs.json."""
    jobs = []
    url = (
        "https://www.xing.com/jobs/search"
        f"?keywords={quote(keyword)}&location={quote(location)}&sort=date&sincePeriod=LAST_24_HOURS"
    )
    old = 0
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        accept_cookies(page)
        page.wait_for_timeout(5000)
        soup = BeautifulSoup(page.content(), "html.parser")

        seen_here = set()
        for a in soup.find_all("a", href=XING_JOB_HREF):
            href = urljoin("https://www.xing.com", a["href"])
            if href in seen_here:
                continue
            seen_here.add(href)

            card = a.find_parent(["article", "li"]) or a
            title = text_of(card.find(["h2", "h3"])) or text_of(a)
            if not title or not is_java_job(title):
                continue

            # Card text is usually: [badge], title, company, location, ... - skip badges/dates
            bits = [
                s.strip() for s in card.stripped_strings
                if s.strip() and s.strip() != title and not XING_NOISE.search(s.strip())
            ]
            company = bits[0] if bits else "N/A"
            loc = bits[1] if len(bits) > 1 else location
            job = make_job(title, company, loc[:60], href, "Xing")
            job["age_hours"] = parse_age_hours(card.get_text(" ", strip=True))
            if too_old(job):
                old += 1
                continue
            jobs.append(job)
            if len(jobs) >= MAX_PER_SEARCH:
                break
    except Exception as e:
        log.error(f"Xing scrape failed: {e}")
    log.info(f"Xing [{keyword}]: {len(jobs)} jobs" + (f" ({old} older ones skipped)" if old else ""))
    return jobs


BA_BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
BA_HEADERS = {"User-Agent": UA, "X-API-Key": "jobboerse-jobsuche"}


def _first(d: dict, *keys, default=""):
    """Return the first non-empty value among several possible field names."""
    for k in keys:
        v = d.get(k)
        if v:
            return v
    return default


def _ba_location(item: dict) -> str:
    loc = item.get("arbeitsort") or item.get("arbeitsorte") or item.get("standort") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    if isinstance(loc, dict):
        return _first(loc, "ort", "stadt", "region", default="Deutschland")
    return str(loc) or "Deutschland"


def scrape_arbeitsagentur(keyword: str, pages: int = 2) -> list:
    """Bundesagentur fuer Arbeit official job search API v6 (no key needed; v4 search is retired).
    veroeffentlichtseit=1 = published in the last day. No `wo` = all of Germany."""
    jobs, total_items, warned = [], 0, False
    try:
        for page in range(1, pages + 1):  # page is 1-based
            r = requests.get(
                f"{BA_BASE}/pc/v6/jobs",
                params={"was": keyword, "angebotsart": 1, "veroeffentlichtseit": 1,
                        "page": page, "size": 50},
                headers=BA_HEADERS, timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            # v6 calls the list "ergebnisliste"; older versions used "stellenangebote"
            items = data.get("ergebnisliste") or data.get("stellenangebote") or []
            total_items += len(items)
            for item in items:
                refnr = _first(item, "refnr", "referenznummer", "refNr")
                titel = _first(item, "titel", "stellenangebotsTitel", "stellentitel")
                title = titel or _first(item, "beruf", "hauptberuf")
                company = _first(item, "arbeitgeber", "arbeitgeberName", "firma", default="N/A")
                if isinstance(company, dict):
                    company = _first(company, "name", "anzeigename", default="N/A")
                if not refnr or not title:
                    if not warned:
                        log.warning(f"Arbeitsagentur: unexpected job format, fields: {list(item)[:15]}")
                        warned = True
                    continue
                # v6 sometimes has only the job category (`beruf`) instead of a title - the
                # search term already filtered for Java, so only filter real titles
                if titel and not is_java_job(titel):
                    continue
                job = make_job(
                    title, company, _ba_location(item),
                    _first(item, "externeUrl") or
                    f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}",
                    "Arbeitsagentur",
                )
                job["refnr"] = refnr
                jobs.append(job)
            if len(items) < 50:
                break  # last page
            time.sleep(1)
    except Exception as e:
        log.warning(f"Arbeitsagentur API failed: {e}")
    log.info(f"Arbeitsagentur [{keyword}]: {len(jobs)} jobs ({total_items} results checked)")
    return jobs


def fetch_ba_description(refnr: str) -> str:
    """Job description from the Arbeitsagentur details API (refnr is Base64-encoded)."""
    code = base64.b64encode(refnr.encode()).decode()
    for version in ("v4", "v3"):
        try:
            r = requests.get(f"{BA_BASE}/pc/{version}/jobdetails/{code}",
                             headers=BA_HEADERS, timeout=20)
            if r.ok:
                d = r.json()
                text = d.get("stellenangebotsBeschreibung") or d.get("stellenbeschreibung") or ""
                if text:
                    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
        except Exception:
            pass
    return ""


# ---------------------------------------------------------------- job descriptions

def fetch_jd_text(job: dict, page) -> str:
    """LinkedIn via plain HTTP; StepStone/Xing need the browser."""
    try:
        if job["source"] == "Arbeitsagentur" and job.get("refnr"):
            text = fetch_ba_description(job["refnr"])
            if text:
                return text[:2500]
        if job["source"] == "LinkedIn":
            m = re.search(r"(\d{6,})$", job["url"])
            url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}" if m else job["url"]
            r = linkedin_get(url)
            if r is None:
                return ""
            soup = BeautifulSoup(r.text, "html.parser")
            el = (soup.select_one("div.show-more-less-html__markup")
                  or soup.select_one("div.description__text"))
        else:
            page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
            accept_cookies(page)
            page.wait_for_timeout(3000)
            soup = BeautifulSoup(page.content(), "html.parser")
            age = date_posted_hours(soup)
            if age is not None:
                job["age_hours"] = age
            el = (soup.select_one("[data-at='job-ad-content']")          # StepStone
                  or soup.select_one("[class*='description']")           # Xing / generic
                  or soup.select_one("main"))
        return text_of(el)[:2500]
    except Exception as e:
        log.error(f"JD fetch failed for {job['url']}: {e}")
        return ""


# ---------------------------------------------------------------- Groq AI

# Groq retires models regularly - if the configured one disappears, try these in order.
GROQ_FALLBACK_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
_groq_model = None  # model that is currently working (cached for the run)


def groq_enabled() -> bool:
    key = CONFIG.get("GROQ_API_KEY", "")
    return bool(key) and key != "YOUR_GROQ_API_KEY_HERE"


def call_groq(prompt: str) -> str:
    global _groq_model
    if not groq_enabled():
        return ""
    candidates = [_groq_model] if _groq_model else (
        [CONFIG.get("GROQ_MODEL", "openai/gpt-oss-120b")] + GROQ_FALLBACK_MODELS
    )
    for model in dict.fromkeys(candidates):  # unique, in order
        for attempt in range(3):
            try:
                body = {
                    "model": model,
                    "max_tokens": 1500,  # reasoning models need room to think before answering
                    "temperature": 0,
                    "messages": [{"role": "user", "content": prompt}],
                }
                if "gpt-oss" in model:
                    body["reasoning_effort"] = "low"
                resp = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {CONFIG['GROQ_API_KEY']}",
                             "Content-Type": "application/json"},
                    json=body,
                    timeout=45,
                )
                if resp.status_code == 429:  # rate limit - back off and retry
                    time.sleep(10 * (attempt + 1))
                    continue
                data = resp.json()
                if "choices" in data:
                    if _groq_model != model:
                        log.info(f"Groq: using model {model}")
                    _groq_model = model
                    return (data["choices"][0]["message"].get("content") or "").strip()
                err = data.get("error", {})
                if err.get("code") in ("model_not_found", "model_decommissioned") or \
                        "decommissioned" in err.get("message", ""):
                    log.warning(f"Groq model {model} unavailable - trying next")
                    break  # try next model
                log.error(f"Groq API error: {data}")
                return ""
            except Exception as e:
                log.error(f"Groq call failed: {e}")
                return ""
    log.error("No working Groq model found - set GROQ_MODEL in config.py "
              "(see https://console.groq.com/docs/models)")
    return ""


NO_AI = {"score": 100, "reason": "AI filtering disabled", "required": [], "you_have": [],
         "you_missing": [], "ai_ok": True}
AI_FAILED = {"score": 0, "reason": "AI scoring failed", "required": [], "you_have": [],
             "you_missing": [], "ai_ok": False}


def ai_analyze_job(job: dict, jd_text: str) -> dict:
    jd_section = (f"\nJOB DESCRIPTION (may be German):\n{jd_text}" if len(jd_text) > 200
                  else "\nJOB DESCRIPTION: not available - judge from the title and company only.")
    prompt = f"""You are a recruiter scoring how well a candidate fits a job in Germany.

CANDIDATE PROFILE:
{CONFIG['CANDIDATE_PROFILE']}

JOB:
Title: {job['title']}
Company: {job['company']}
Location: {job['location']}{jd_section}

SCORING SCALE (score = how worthwhile it is for this candidate to apply):
- 85-100: core stack matches - Java/Spring Boot backend, or full stack with Java/Spring + Angular/TypeScript - and seniority fits
- 70-84: Java role, most required skills match, a few gaps
- 50-69: Java is part of the role but the focus is elsewhere (e.g. Kotlin, Go, a niche product), or several gaps;
  also full stack roles with a different backend (Node.js, .NET) but an Angular/TypeScript frontend
- 25-49: Java is only a minor part, or seniority/domain clearly does not fit
- 0-24: different stack entirely (e.g. pure .NET, PHP, embedded C), or not a developer role
Rules:
- Never give a low score just because the description is missing or written in German.
- Language: if the job requires fluent/C1 German and the profile does not show that level,
  lower the score by at most 15 and mention "German C1 required" in "reason". If the profile lists no German level, do not penalise.
- Missing "nice to have" tools (a specific cloud, CI tool, etc.) cost only a few points each.

Respond ONLY with this JSON (no extra text, no markdown):
{{
  "score": <integer 0-100>,
  "reason": "<one sentence: main reason for the score>",
  "required": ["<top 5 technical skills the job needs>"],
  "you_have": ["<which of those the candidate has>"],
  "you_missing": ["<which of those the candidate lacks>"]
}}
"""
    if not groq_enabled():
        return dict(NO_AI)
    text = call_groq(prompt)
    if not text:
        return dict(AI_FAILED)
    try:
        text = re.sub(r"```json|```", "", text).strip()
        text = text[text.find("{"): text.rfind("}") + 1]
        data = json.loads(text)
        return {
            "score": int(data.get("score", 0)),
            "reason": data.get("reason", ""),
            "required": data.get("required", []),
            "you_have": data.get("you_have", []),
            "you_missing": data.get("you_missing", []),
            "ai_ok": True,
        }
    except Exception as e:
        log.error(f"AI parse failed for '{job['title']}': {e} | raw: {text[:300]}")
        return dict(AI_FAILED)


# ---------------------------------------------------------------- notifiers

def send_telegram(jobs: list):
    token, chat_id = CONFIG["TELEGRAM_BOT_TOKEN"], CONFIG["TELEGRAM_CHAT_ID"]
    if not token or token == "YOUR_BOT_TOKEN_HERE":
        log.warning("Telegram credentials missing - skipping")
        return

    blocks = [f"Java Jobs in Germany - {len(jobs)} new matches ({datetime.now():%d %b %Y})\n"]
    for i, job in enumerate(jobs, 1):
        score = job.get("score", 100)
        bar = "+" * (score // 20) + "-" * (5 - score // 20)
        blocks.append(
            f"{i}. {job['title']}\n"
            f"   Company  : {job['company']}\n"
            f"   Location : {job['location']}\n"
            f"   Source   : {job['source']}\n"
            f"   Match    : {score}% [{bar}]\n"
            f"   Summary  : {job.get('reason', '')}\n"
            f"   Required : {', '.join(job.get('required', [])) or 'N/A'}\n"
            f"   You Have : {', '.join(job.get('you_have', [])) or 'N/A'}\n"
            f"   Missing  : {', '.join(job.get('you_missing', [])) or 'None'}\n"
            f"   Apply    : {job['url']}\n"
        )

    # Split on job boundaries so no listing gets cut in half
    chunks, cur = [], ""
    for b in blocks:
        if len(cur) + len(b) > 4000:
            chunks.append(cur)
            cur = ""
        cur += b + "\n"
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True},
                timeout=10,
            )
            time.sleep(0.5)
        except Exception as e:
            log.error(f"Telegram send failed: {e}")
    log.info(f"Telegram: sent {len(jobs)} jobs in {len(chunks)} message(s)")


def send_gmail(jobs: list, sources: list):
    sender, password, recipient = CONFIG["GMAIL_ADDRESS"], CONFIG["GMAIL_APP_PASSWORD"], CONFIG["NOTIFY_EMAIL"]
    if not sender or sender == "your_gmail@gmail.com" or not password \
            or password.startswith("PASTE_"):
        log.warning("Gmail credentials missing - skipping")
        return

    def score_color(s):
        return "#2e7d32" if s >= 80 else "#f57c00" if s >= 60 else "#c62828"

    def badge(items, color):
        return " ".join(
            f'<span style="display:inline-block;margin:2px;padding:2px 8px;border-radius:10px;'
            f'background:{color};color:white;font-size:12px">{i}</span>' for i in items
        ) if items else "<i>N/A</i>"

    rows = "".join(
        f"""<tr><td style="padding:14px;border-bottom:1px solid #eee;vertical-align:top">
            <a href="{j['url']}" style="font-size:15px;font-weight:bold;color:#1a73e8;text-decoration:none">{j['title']}</a><br>
            <span style="color:#555;font-size:13px">{j['company']} | {j['location']} | {j['source']}</span><br><br>
            <span style="display:inline-block;margin-bottom:6px;padding:3px 10px;border-radius:12px;
                         background:{score_color(j.get('score', 100))};color:white;font-size:13px;font-weight:bold">
              {j.get('score', 100)}% Match</span>
            <span style="color:#555;font-size:13px;margin-left:6px">{j.get('reason', '')}</span><br><br>
            <b style="font-size:12px">Required Skills:</b><br>{badge(j.get('required', []), '#1565c0')}<br><br>
            <b style="font-size:12px">You Have:</b><br>{badge(j.get('you_have', []), '#2e7d32')}<br><br>
            <b style="font-size:12px">You Are Missing:</b><br>{badge(j['you_missing'], '#c62828') if j.get('you_missing') else '<span style="color:green">Nothing - full match!</span>'}
        </td></tr>"""
        for j in jobs
    )
    html = f"""<html><body style="font-family:Arial,sans-serif;color:#333;max-width:700px;margin:auto">
      <h2 style="color:#1a73e8">Germany Java Job Hunter - {len(jobs)} New Jobs</h2>
      <p>Searched at: <b>{now_str()}</b> | Min match: <b>{CONFIG['MIN_MATCH_SCORE']}%</b></p>
      <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;border:1px solid #eee">{rows}</table>
      <br><p style="color:#999;font-size:12px">Sources: {', '.join(sources)}</p>
    </body></html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"{len(jobs)} New Java Jobs in Germany - {datetime.now():%d %b %Y}"
    msg["From"], msg["To"] = sender, recipient
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(sender, password)
            server.sendmail(sender, recipient, msg.as_string())
        log.info(f"Gmail: sent digest with {len(jobs)} jobs to {recipient}")
    except Exception as e:
        log.error(f"Gmail send failed: {e}")


def notion_rich(text: str) -> list:
    return [{"type": "text", "text": {"content": text[:2000]}}]


def add_to_notion(notion, job: dict, jd_text: str):
    """Adds one job as a row in your Notion job tracker (idea taken from the GitHub script)."""
    page = notion.pages.create(
        parent={"database_id": CONFIG["NOTION_DB_ID"]},
        properties={
            "Company": {"title": notion_rich(job["company"])},
            "Link": {"url": job["url"]},
            "Stage": {"status": {"name": "To apply"}},
            "Position": {"rich_text": notion_rich(job["title"])},
        },
    )

    def para(t):
        return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": notion_rich(t)}}

    def head(t):
        return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": notion_rich(t)}}

    blocks = [
        head("Match"),
        para(f"{job['score']}% - {job.get('reason', '')}"),
        para(f"Required: {', '.join(job.get('required', [])) or 'N/A'}"),
        para(f"Missing: {', '.join(job.get('you_missing', [])) or 'None'}"),
        para(f"Source: {job['source']} | Location: {job['location']}"),
        head("Job Description"),
    ]
    jd = jd_text or "No description available"
    blocks += [para(jd[i:i + 1900]) for i in range(0, len(jd), 1900)]
    notion.blocks.children.append(block_id=page["id"], children=blocks[:100])


# ---------------------------------------------------------------- main run

def run_job_hunt():
    log.info("=" * 55)
    log.info("Starting daily Java job hunt...")
    seen = load_seen()
    all_jobs = []

    ENABLE_LINKEDIN = CONFIG.get("ENABLE_LINKEDIN", True)
    ENABLE_STEPSTONE = CONFIG.get("ENABLE_STEPSTONE", True)
    ENABLE_XING = CONFIG.get("ENABLE_XING", True)
    ENABLE_ARBEITSAGENTUR = CONFIG.get("ENABLE_ARBEITSAGENTUR", False)

    keywords = CONFIG.get("KEYWORDS", ["Java Developer", "Spring Boot Developer", "Java Backend Developer"])
    sources = [n for n, on in [("LinkedIn", ENABLE_LINKEDIN), ("StepStone", ENABLE_STEPSTONE),
                               ("Xing", ENABLE_XING), ("Arbeitsagentur", ENABLE_ARBEITSAGENTUR)] if on]

    notion = None
    if CONFIG.get("NOTION_KEY") and CONFIG.get("NOTION_DB_ID") and NotionClient:
        notion = NotionClient(auth=CONFIG["NOTION_KEY"])

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=CONFIG.get("HEADLESS", True))
        context = browser.new_context(user_agent=UA, locale="de-DE", viewport={"width": 1366, "height": 900})
        page = context.new_page()

        for kw in keywords:
            if ENABLE_LINKEDIN:
                all_jobs += scrape_linkedin(kw, CONFIG["LOCATION_EN"], seen=seen)
            if ENABLE_STEPSTONE:
                all_jobs += scrape_stepstone(page, kw)
            if ENABLE_XING:
                all_jobs += scrape_xing(page, kw, CONFIG["LOCATION_DE"])
        if ENABLE_ARBEITSAGENTUR:
            for kw in CONFIG.get("ARBEITSAGENTUR_KEYWORDS", ["Java Entwickler", "Java Developer"]):
                all_jobs += scrape_arbeitsagentur(kw)

        # Deduplicate by URL and by title+company (same job posted on several boards)
        unique, keys = [], set()
        for j in all_jobs:
            k2 = (j["title"].lower(), j["company"].lower())
            if j["url"] in keys or (j["company"] != "N/A" and k2 in keys):
                continue
            keys.update({j["url"], k2})
            unique.append(j)

        new_jobs = [j for j in unique if j["url"] not in seen][:MAX_JOBS_PER_RUN]
        log.info(f"{len(unique)} unique jobs, {len(new_jobs)} new - fetching JDs and running AI...")

        matched, failed = [], 0
        for i, job in enumerate(new_jobs):
            jd_text = fetch_jd_text(job, page)
            if too_old(job):
                job["ai_ok"] = True  # mark as seen so it is never checked again
                log.info(f"  [too old: {job['age_hours']:.0f}h] {job['title']} @ {job['company']} ({job['source']})")
                continue
            job.update(ai_analyze_job(job, jd_text))
            if not job["ai_ok"]:
                failed += 1
                log.warning(f"  [AI failed] {job['title']} @ {job['company']} - will retry next run")
                if failed >= 3 and failed == i + 1:
                    log.error("AI failing on every job - stopping early. Fix Groq, then run again.")
                    break
                continue
            log.info(f"  [{job['score']}%] {job['title']} @ {job['company']} ({job['source']}) "
                     f"| JD {len(jd_text)} chars | {job.get('reason', '')}")
            if job["score"] >= CONFIG["MIN_MATCH_SCORE"]:
                job["_jd"] = jd_text
                matched.append(job)
            time.sleep(2)  # polite to sites + Groq free-tier limits

        browser.close()

    log.info(f"{len(matched)} jobs passed {CONFIG['MIN_MATCH_SCORE']}% threshold")

    if matched:
        matched.sort(key=lambda j: j["score"], reverse=True)
        send_telegram(matched)
        send_gmail(matched, sources)
        if notion:
            for job in matched:
                try:
                    add_to_notion(notion, job, job.get("_jd", ""))
                except Exception as e:
                    log.error(f"Notion add failed for {job['title']}: {e}")
            log.info(f"Notion: added {len(matched)} jobs")
    else:
        log.info("No new matched jobs today - nothing sent")

    # Only mark jobs as seen once the AI actually scored them, so failures get retried
    seen.update(j["url"] for j in new_jobs if j.get("ai_ok"))
    save_seen(seen)
    if schedule.next_run():
        log.info(f"Next run at {schedule.next_run():%H:%M}")
    log.info("=" * 55)


# ---------------------------------------------------------------- scheduler

def safe_run():
    """One crash (site down, network blip) must not kill the hourly loop."""
    try:
        run_job_hunt()
    except Exception as e:
        log.exception(f"Run crashed - will try again next time: {e}")


if __name__ == "__main__":
    interval = CONFIG.get("INTERVAL_MINUTES")  # e.g. 60 = every hour; None/0 = daily at RUN_AT
    run_at = CONFIG.get("RUN_AT", "08:00")
    log.info("Germany Java Job Hunter Bot started!")
    log.info(f"Min match : {CONFIG['MIN_MATCH_SCORE']}%")

    # `python job_hunter.py --once` = single run (use this with Windows Task Scheduler / cron)
    if "--once" in sys.argv:
        run_job_hunt()
        sys.exit(0)

    if interval:
        log.info(f"Schedule  : every {interval} minutes (only new jobs are sent)")
        schedule.every(int(interval)).minutes.do(safe_run)
    else:
        log.info(f"Schedule  : every day at {run_at}")
        schedule.every().day.at(run_at).do(safe_run)

    if CONFIG.get("RUN_ON_START", True):
        safe_run()

    while True:
        schedule.run_pending()
        time.sleep(30)
