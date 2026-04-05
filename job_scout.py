#!/usr/bin/env python3
"""Search and score relevant PM jobs, then export an Excel tracker + summary."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import openpyxl
from bs4 import BeautifulSoup
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

REPO_ROOT = Path(__file__).resolve().parent
SEEN_JOBS_PATH = REPO_ROOT / "seen_jobs.json"
SUMMARY_PATH = REPO_ROOT / "summary.md"

TITLE_QUERIES = [
    "lead%20product%20manager",
    "staff%20product%20manager",
    "principal%20product%20manager",
    "group%20product%20manager",
    "senior%20product%20manager",
]

LOCATION_CONFIGS = [
    {"name": "Bangalore", "query": "Bangalore%2C%20India", "remote_only": False},
    {"name": "Dubai", "query": "Dubai%2C%20United%20Arab%20Emirates", "remote_only": False},
    {"name": "Netherlands", "query": "Netherlands", "remote_only": False},
    {"name": "Remote India", "query": "India", "remote_only": True},
]

TITLE_PATTERN = re.compile(
    r"\b("
    r"lead\s+product\s+manager|"
    r"staff\s+product\s+manager|"
    r"principal\s+product\s+manager|"
    r"group\s+product\s+manager|"
    r"senior\s+product\s+manager|"
    r"sr\.?\s+product\s+manager"
    r")\b",
    re.IGNORECASE,
)

MAX_NEW_JOBS_PER_LOCATION = 10
REMOTE_INDIA_TARGET = 10
LINK_STYLE = Font(color="0563C1", underline="single")

STOPWORDS = {
    "about",
    "across",
    "ability",
    "above",
    "after",
    "again",
    "all",
    "also",
    "among",
    "and",
    "any",
    "are",
    "around",
    "back",
    "because",
    "been",
    "being",
    "below",
    "between",
    "both",
    "build",
    "building",
    "business",
    "candidate",
    "candidates",
    "company",
    "customers",
    "cross",
    "data",
    "design",
    "drive",
    "driving",
    "experience",
    "features",
    "from",
    "have",
    "high",
    "into",
    "job",
    "join",
    "lead",
    "manager",
    "market",
    "more",
    "must",
    "needs",
    "our",
    "product",
    "products",
    "role",
    "team",
    "teams",
    "that",
    "the",
    "their",
    "this",
    "through",
    "with",
    "work",
    "working",
    "years",
    "you",
    "your",
}


def get_today() -> str:
    """Return today's date using shell date command, with Python fallback."""
    try:
        result = subprocess.run(
            ["date", "+%Y-%m-%d"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return datetime.utcnow().strftime("%Y-%m-%d")


TODAY = get_today()
OUTPUT_DIR = REPO_ROOT / "output" / TODAY


def clean_text(text: str) -> str:
    """Collapse whitespace and trim."""
    return re.sub(r"\s+", " ", text or "").strip()


def run_curl(url: str, timeout: int = 35, retries: int = 2) -> str:
    """Fetch content with curl."""
    cmd = [
        "curl",
        "-s",
        "-L",
        "-H",
        (
            "User-Agent: Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        url,
    ]
    for attempt in range(retries + 1):
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode == 0 and result.stdout:
                return result.stdout
        except subprocess.TimeoutExpired:
            pass
        if attempt < retries:
            time.sleep(1.5 + attempt)
    return ""


def load_candidate_profile() -> dict[str, Any]:
    """Load candidate profile from base_resume.py."""
    base_resume_path = REPO_ROOT / "base_resume.py"
    spec = importlib.util.spec_from_file_location("base_resume", base_resume_path)
    if spec is None or spec.loader is None:
        return {}
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, "BASE_CONTENT", {})


def load_seen_jobs(today: str) -> dict[str, dict[str, str]]:
    """Load seen_jobs and prune entries older than 14 days."""
    if not SEEN_JOBS_PATH.exists():
        return {}
    try:
        with SEEN_JOBS_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        return {}

    cutoff = datetime.strptime(today, "%Y-%m-%d") - timedelta(days=14)
    pruned: dict[str, dict[str, str]] = {}
    for job_id, meta in data.items():
        date_str = str(meta.get("date", "")).strip()
        company = clean_text(str(meta.get("company", "Unknown")))
        try:
            job_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            continue
        if job_date >= cutoff:
            pruned[job_id] = {"date": date_str, "company": company or "Unknown"}
    return pruned


def title_matches(title: str) -> bool:
    """Keep only allowed PM titles."""
    return bool(TITLE_PATTERN.search(title or ""))


def extract_job_id(card: Any, url: str) -> str:
    """Extract LinkedIn job ID from data-entity-urn, fallback to URL digits."""
    urn_attrs = []
    if card.has_attr("data-entity-urn"):
        urn_attrs.append(card.get("data-entity-urn", ""))
    for div in card.find_all("div", attrs={"data-entity-urn": True}):
        urn_attrs.append(div.get("data-entity-urn", ""))
    for urn in urn_attrs:
        match = re.search(r"urn:li:jobPosting:(\d+)", urn)
        if match:
            return match.group(1)

    parsed = urlparse(url)
    path_match = re.findall(r"(\d{7,})", parsed.path or "")
    if path_match:
        return path_match[-1]
    full_match = re.findall(r"(\d{7,})", url)
    return full_match[-1] if full_match else ""


def parse_linkedin_search_results(html: str, location_name: str) -> list[dict[str, Any]]:
    """Parse LinkedIn jobs guest search HTML cards."""
    if not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for li in soup.find_all("li"):
        link_el = li.select_one("a.base-card__full-link") or li.find(
            "a",
            href=re.compile(r"/jobs/view/"),
        )
        title_el = li.select_one("h3.base-search-card__title") or li.find("h3")
        if not link_el or not title_el:
            continue

        title = clean_text(title_el.get_text(" ", strip=True))
        if not title:
            continue

        company_el = li.select_one("h4.base-search-card__subtitle") or li.find("h4")
        if company_el is None:
            company_el = li.find("a", class_=re.compile(r"hidden-nested-link|subtitle", re.I))
        company = clean_text(company_el.get_text(" ", strip=True)) if company_el else "Unknown"

        city_el = li.select_one("span.job-search-card__location") or li.find(
            "span",
            class_=re.compile(r"location", re.IGNORECASE),
        )
        city = clean_text(city_el.get_text(" ", strip=True)) if city_el else ""

        href = clean_text(link_el.get("href", ""))
        if not href:
            continue
        job_url = urljoin("https://www.linkedin.com", href)
        job_id = extract_job_id(li, job_url)
        if not job_id or job_id in seen_ids:
            continue

        seen_ids.add(job_id)
        jobs.append(
            {
                "job_id": job_id,
                "title": title,
                "company": company or "Unknown",
                "url": job_url,
                "location_group": location_name,
                "city": city,
            }
        )
    return jobs


def search_location_jobs(
    location_cfg: dict[str, Any],
    seen_jobs: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    """Search LinkedIn guest API for one location and deduplicate against seen jobs."""
    location_name = location_cfg["name"]
    loc_query = location_cfg["query"]
    is_remote_only = bool(location_cfg["remote_only"])
    max_pages = 8 if is_remote_only else 3

    collected: list[dict[str, Any]] = []
    skipped_seen: list[dict[str, str]] = []
    local_seen_ids: set[str] = set()

    saw_non_empty_response = False
    saw_any_cards = False

    for title_query in TITLE_QUERIES:
        for page_idx in range(max_pages):
            start = page_idx * 25
            url = (
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                f"?keywords={title_query}&location={loc_query}&f_TPR=r86400"
            )
            if is_remote_only:
                url += "&f_WT=2"
            url += f"&start={start}"

            print(f"Fetching {location_name} | {title_query} | start={start}")
            html = run_curl(url, timeout=35, retries=2)
            if html.strip():
                saw_non_empty_response = True
            parsed_jobs = parse_linkedin_search_results(html, location_name)
            if parsed_jobs:
                saw_any_cards = True
            elif page_idx > 0:
                break

            for job in parsed_jobs:
                job_id = job["job_id"]
                if job_id in local_seen_ids:
                    continue
                local_seen_ids.add(job_id)

                if not title_matches(job["title"]):
                    continue

                if job_id in seen_jobs:
                    seen_date = seen_jobs[job_id].get("date", "unknown")
                    print(f"Skipped (seen on {seen_date}): {job['title']} at {job['company']}")
                    skipped_seen.append(
                        {
                            "title": job["title"],
                            "company": job["company"],
                            "date": seen_date,
                        }
                    )
                    continue

                collected.append(job)
                if len(collected) >= MAX_NEW_JOBS_PER_LOCATION:
                    break

            if len(collected) >= MAX_NEW_JOBS_PER_LOCATION:
                break
            time.sleep(0.6)

        if len(collected) >= MAX_NEW_JOBS_PER_LOCATION:
            break

    if is_remote_only and len(collected) < REMOTE_INDIA_TARGET:
        print(
            f"Remote India target not met ({len(collected)}/{REMOTE_INDIA_TARGET}); "
            "keeping all available roles."
        )

    blocked_or_empty = not saw_non_empty_response or not saw_any_cards
    return collected[:MAX_NEW_JOBS_PER_LOCATION], skipped_seen, blocked_or_empty


def extract_section_lines(
    text: str,
    start_markers: list[str],
    stop_markers: list[str],
    max_lines: int = 8,
) -> list[str]:
    """Extract section lines following likely heading markers."""
    lines = [clean_text(line) for line in text.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return []

    start_idx = -1
    lowered = [line.lower() for line in lines]
    for idx, line in enumerate(lowered):
        if any(marker in line for marker in start_markers):
            start_idx = idx + 1
            break

    if start_idx == -1:
        return []

    output = []
    for line in lines[start_idx:]:
        low = line.lower()
        if any(marker in low for marker in stop_markers):
            break
        if len(line) < 3:
            continue
        if line in output:
            continue
        output.append(line)
        if len(output) >= max_lines:
            break
    return output


def extract_keywords(jd_text: str, min_keywords: int = 5, max_keywords: int = 8) -> list[str]:
    """Extract top JD keywords."""
    text = jd_text.lower()
    keyword_defs = [
        ("consumer products", [r"consumer[- ]facing", r"\bconsumer\b", r"\bb2c\b"]),
        ("marketplace", [r"\bmarketplace\b", r"two[- ]sided", r"2[- ]sided"]),
        ("growth", [r"\bgrowth\b", r"user growth", r"acquisition"]),
        ("experimentation", [r"\ba/?b testing\b", r"\bexperiment", r"hypothesis"]),
        ("conversion optimization", [r"\bconversion\b", r"\bfunnel\b", r"retention"]),
        ("fintech", [r"\bfintech\b", r"digital banking", r"lending", r"deposits"]),
        ("e-commerce", [r"\be-?commerce\b", r"\bretail\b", r"catalog", r"discovery"]),
        ("mobility/logistics", [r"\bmobility\b", r"transport", r"\blogistics\b", r"rides"]),
        ("platform", [r"platform product", r"internal platform", r"api platform"]),
        ("ai/ml", [r"\bai\b", r"machine learning", r"\bml\b", r"artificial intelligence"]),
        ("stakeholder management", [r"stakeholder", r"cross[- ]functional"]),
        ("regulated environment", [r"regulated", r"regulatory", r"compliance"]),
        ("international", [r"international", r"multi[- ]market", r"multi[- ]country", r"global"]),
    ]

    found: list[str] = []
    for label, patterns in keyword_defs:
        if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns):
            found.append(label)

    if len(found) < min_keywords:
        tokens = re.findall(r"[a-zA-Z]{4,}", text)
        freq = Counter(tok for tok in tokens if tok not in STOPWORDS)
        for token, _ in freq.most_common(25):
            if token not in found:
                found.append(token)
            if len(found) >= max_keywords:
                break

    return found[:max_keywords]


def fetch_job_description(job_id: str) -> dict[str, Any]:
    """Fetch full JD HTML and parse key sections + keywords."""
    url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
    html = run_curl(url, timeout=35, retries=2)
    if not html.strip():
        return {
            "jd_html": "",
            "jd_text": "",
            "responsibilities": [],
            "qualifications": [],
            "keywords": [],
        }

    soup = BeautifulSoup(html, "html.parser")
    desc_el = soup.select_one("div.show-more-less-html__markup")
    if desc_el is None:
        desc_el = soup.find("div", class_=re.compile(r"description|show-more-less", re.IGNORECASE))
    if desc_el is None:
        desc_el = soup

    jd_text = clean_text(desc_el.get_text("\n", strip=True))
    responsibilities = extract_section_lines(
        jd_text,
        start_markers=[
            "responsibilities",
            "what you'll do",
            "what you will do",
            "key duties",
            "about the role",
        ],
        stop_markers=[
            "qualifications",
            "requirements",
            "what you'll bring",
            "preferred",
            "benefits",
            "about us",
        ],
    )
    qualifications = extract_section_lines(
        jd_text,
        start_markers=[
            "qualifications",
            "requirements",
            "what you'll bring",
            "what you will bring",
            "basic qualifications",
            "preferred qualifications",
        ],
        stop_markers=[
            "benefits",
            "about us",
            "equal opportunity",
            "compensation",
            "responsibilities",
        ],
    )
    keywords = extract_keywords(jd_text)

    return {
        "jd_html": html,
        "jd_text": jd_text,
        "responsibilities": responsibilities,
        "qualifications": qualifications,
        "keywords": keywords,
    }


def has_any(text: str, patterns: list[str]) -> bool:
    """Regex any-match helper."""
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def exclusion_reason(company: str, jd_text: str) -> tuple[bool, str]:
    """Return exclusion decision + reason."""
    text = jd_text.lower()
    company_lower = company.lower()

    payment_focus_patterns = [
        r"payment processing",
        r"payment gateway",
        r"payment infrastructure",
        r"payment rails",
        r"payment orchestration",
    ]
    payment_hits = sum(1 for p in payment_focus_patterns if re.search(p, text))
    if payment_hits >= 2:
        return True, "Role is primarily focused on payment processing/gateway/infrastructure."

    b2b_signals = [
        r"\bb2b saas\b",
        r"enterprise software",
        r"enterprise saas",
        r"sell to businesses",
        r"enterprise customers",
    ]
    consumer_signals = [
        r"\bconsumer\b",
        r"consumer[- ]facing",
        r"\bb2c\b",
        r"marketplace",
        r"end user",
    ]
    if sum(1 for p in b2b_signals if re.search(p, text)) >= 2 and not has_any(text, consumer_signals):
        return True, "Pure B2B SaaS role with no consumer-facing component."

    staffing_terms = [
        r"staffing",
        r"recruitment agency",
        r"on behalf of (an?|our) client",
        r"hiring for (an?|our) client",
        r"third[- ]party recruiter",
    ]
    staffing_companies = [
        "staffing",
        "recruit",
        "manpower",
        "randstad",
        "adecco",
        "michael page",
        "robert half",
        "hays",
    ]
    if has_any(text, staffing_terms) or any(term in company_lower for term in staffing_companies):
        return True, "Staffing/recruitment posting on behalf of clients."

    niche_patterns = [
        r"\b5\+?\s+years?.*healthcare compliance",
        r"\bphd\b.*\bml\b.*required",
        r"\bpharma\b.*required",
        r"\bmedical device\b.*required",
        r"\bcpa\b.*required",
        r"\bbar admission\b.*required",
    ]
    for pattern in niche_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True, "JD requires niche domain expertise absent in candidate profile."

    return False, ""


def compute_relevance_score(jd_text: str) -> tuple[int, list[str]]:
    """Score job relevance (1-10) using requested rubric."""
    text = jd_text.lower()
    score = 1
    reasons: list[str] = []

    if has_any(text, [r"consumer[- ]facing", r"\bmarketplace\b", r"two[- ]sided", r"2[- ]sided"]):
        score += 3
        reasons.append("+3 consumer-facing/marketplace")

    if has_any(text, [r"\bgrowth\b", r"\ba/?b testing\b", r"\bexperiment", r"\bconversion\b", r"\bfunnel\b"]):
        score += 2
        reasons.append("+2 growth/experimentation")

    fintech_consumer = has_any(
        text,
        [r"\bfintech\b", r"digital banking", r"\blending\b", r"\bdeposits?\b", r"consumer finance"],
    )
    payment_rails = has_any(text, [r"payment rails", r"payment infrastructure", r"payment gateway", r"payment processing"])
    if fintech_consumer and not payment_rails:
        score += 2
        reasons.append("+2 consumer fintech")

    if has_any(text, [r"\be-?commerce\b", r"\bretail\b", r"catalog", r"product discovery", r"shopping"]):
        score += 2
        reasons.append("+2 ecommerce/retail/catalog")

    if has_any(text, [r"\bmobility\b", r"\btransport", r"\blogistics\b", r"\brides?\b", r"\bdelivery\b"]):
        score += 1
        reasons.append("+1 mobility/logistics")

    if has_any(text, [r"platform product", r"internal platform", r"platform for product teams", r"developer platform"]):
        score += 1
        reasons.append("+1 platform products")

    if has_any(text, [r"\bai\b", r"\bml\b", r"machine learning", r"artificial intelligence", r"ai/ml"]):
        score += 1
        reasons.append("+1 AI/ML PM")

    if has_any(text, [r"international", r"multi[- ]market", r"multi[- ]country", r"global"]):
        score += 1
        reasons.append("+1 international scope")

    if has_any(text, [r"stakeholder", r"cross[- ]functional", r"leadership across"]):
        score += 1
        reasons.append("+1 stakeholder/cross-functional leadership")

    if has_any(text, [r"regulated", r"regulatory", r"compliance", r"risk controls"]):
        score += 1
        reasons.append("+1 regulated environment")

    heavy_engineering = has_any(
        text,
        [r"distributed systems", r"system architecture", r"infrastructure", r"technical architecture", r"low[- ]level design"],
    )
    product_strategy_present = has_any(
        text,
        [r"product strategy", r"product vision", r"user outcomes", r"roadmap", r"customer problems"],
    )
    if heavy_engineering and not product_strategy_present:
        score -= 2
        reasons.append("-2 heavy engineering focus with limited strategy")

    if has_any(text, [r"\bphd\b.*required", r"\bmd\b.*required", r"healthcare compliance experience required"]):
        score -= 1
        reasons.append("-1 niche domain requirement")

    score = max(1, min(10, score))
    return score, reasons


def unwrap_ddg_url(href: str) -> str:
    """Extract destination URL from DDG redirect links."""
    if not href:
        return ""
    if href.startswith("//"):
        href = f"https:{href}"
    elif href.startswith("/"):
        href = f"https://duckduckgo.com{href}"

    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc:
        query = parse_qs(parsed.query)
        uddg = query.get("uddg", [""])[0]
        if uddg:
            return unquote(uddg)
    return href


def person_name_from_text(title_text: str, snippet_text: str, profile_url: str) -> str:
    """Extract probable person name from DDG result title/snippet."""
    candidates = []
    if title_text:
        candidates.append(re.split(r"\s[-|–]\s", title_text)[0])
    if snippet_text:
        snippet_name = re.match(r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})", snippet_text)
        if snippet_name:
            candidates.append(snippet_name.group(1))

    for cand in candidates:
        cand = clean_text(re.sub(r"\bLinkedIn\b", "", cand, flags=re.IGNORECASE))
        if re.fullmatch(r"[A-Za-z][A-Za-z\.\-']+(?:\s+[A-Za-z][A-Za-z\.\-']+){1,3}", cand):
            return cand

    parsed = urlparse(profile_url)
    path_parts = [p for p in parsed.path.split("/") if p]
    if len(path_parts) >= 2 and path_parts[0] == "in":
        slug = path_parts[1]
        slug = re.sub(r"[-_0-9]+", " ", slug)
        slug = clean_text(slug.title())
        if slug:
            return slug
    return ""


def seniority_rank(text: str) -> int:
    """Rank product leaders by seniority."""
    low = text.lower()
    if re.search(r"\bcpo\b|chief product officer", low):
        return 100
    if re.search(r"\bsvp\b.*product|senior vice president.*product", low):
        return 95
    if re.search(r"\bvp\b.*product|vice president.*product", low):
        return 90
    if "head of product" in low:
        return 85
    if re.search(r"director of product|product director", low):
        return 75
    if "group product manager" in low:
        return 65
    if "lead product manager" in low:
        return 55
    if "product manager" in low:
        return 40
    return 10


def parse_ddg_people_results(html: str) -> list[dict[str, str]]:
    """Parse DDG result page and extract LinkedIn person profiles."""
    if not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[dict[str, str]] = []

    for result in soup.select("div.result"):
        link_el = result.select_one("a.result__a")
        if link_el is None:
            link_el = result.find("a", href=True)
        if link_el is None:
            continue

        raw_href = clean_text(link_el.get("href", ""))
        href = unwrap_ddg_url(raw_href)
        if "linkedin.com/in/" not in href:
            continue

        title_text = clean_text(link_el.get_text(" ", strip=True))
        snippet_el = result.select_one(".result__snippet")
        snippet_text = clean_text(snippet_el.get_text(" ", strip=True)) if snippet_el else ""
        combined = clean_text(f"{title_text} {snippet_text}")
        name = person_name_from_text(title_text, snippet_text, href)
        rank = seniority_rank(combined)

        candidates.append(
            {
                "leader_name": name or "N/A",
                "leader_linkedin_url": href,
                "rank": str(rank),
            }
        )

    candidates.sort(key=lambda item: int(item["rank"]), reverse=True)
    deduped: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for cand in candidates:
        if cand["leader_linkedin_url"] in seen_urls:
            continue
        seen_urls.add(cand["leader_linkedin_url"])
        deduped.append(cand)
    return deduped


def find_product_leader(company: str) -> tuple[str, str]:
    """Find most senior product leader from LinkedIn profiles indexed by DDG."""
    query_a = (
        "\"VP Product\" OR \"Head of Product\" OR \"Director Product\" OR \"CPO\" "
        f"site:linkedin.com/in \"{company}\""
    )
    html_a = run_curl(f"https://html.duckduckgo.com/html/?q={quote_plus(query_a)}", timeout=30, retries=1)
    candidates = parse_ddg_people_results(html_a)
    if candidates:
        top = candidates[0]
        return top["leader_name"], top["leader_linkedin_url"]

    query_b = f"\"Product\" \"{company}\" site:linkedin.com/in"
    html_b = run_curl(f"https://html.duckduckgo.com/html/?q={quote_plus(query_b)}", timeout=30, retries=1)
    candidates = parse_ddg_people_results(html_b)
    if candidates:
        top = candidates[0]
        return top["leader_name"], top["leader_linkedin_url"]
    return "N/A", "N/A"


def registered_domain(hostname: str) -> str:
    """Best-effort registered domain extraction."""
    host = hostname.lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if parts[-2] in {"co", "com", "org", "net"} and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def find_company_domain(company: str) -> str:
    """Find company website domain from DDG official website query."""
    query = f"{company} official website"
    html = run_curl(f"https://html.duckduckgo.com/html/?q={quote_plus(query)}", timeout=25, retries=1)
    if not html.strip():
        return ""

    blocked_domains = {
        "linkedin.com",
        "glassdoor.com",
        "indeed.com",
        "wikipedia.org",
        "crunchbase.com",
        "bloomberg.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "youtube.com",
    }
    soup = BeautifulSoup(html, "html.parser")
    for result in soup.select("div.result"):
        link_el = result.select_one("a.result__a")
        if link_el is None:
            link_el = result.find("a", href=True)
        if link_el is None:
            continue
        href = unwrap_ddg_url(clean_text(link_el.get("href", "")))
        if not href.startswith("http"):
            continue
        netloc = registered_domain(urlparse(href).netloc)
        if not netloc:
            continue
        if any(netloc.endswith(bad) for bad in blocked_domains):
            continue
        return netloc
    return ""


def split_name(full_name: str) -> tuple[str, str]:
    """Split person name into first and last."""
    parts = re.findall(r"[A-Za-z]+", full_name or "")
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0].lower(), ""
    return parts[0].lower(), parts[-1].lower()


def hunter_find_email(domain: str, first_name: str, last_name: str) -> tuple[str, str]:
    """Attempt Hunter.io email finder with confidence >= 70."""
    hunter_api_key = os.getenv("HUNTER_API_KEY", "").strip()
    if not hunter_api_key or not domain or not first_name or not last_name:
        return "", ""

    url = (
        "https://api.hunter.io/v2/email-finder"
        f"?domain={quote_plus(domain)}"
        f"&first_name={quote_plus(first_name)}"
        f"&last_name={quote_plus(last_name)}"
        f"&api_key={quote_plus(hunter_api_key)}"
    )
    raw = run_curl(url, timeout=20, retries=1)
    if not raw.strip():
        return "", ""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "", ""

    data = payload.get("data", {})
    email = clean_text(str(data.get("email", "")))
    confidence = int(data.get("score") or data.get("confidence") or 0)
    if email and confidence >= 70:
        return email, "Hunter.io (verified)"
    return "", ""


def guessed_emails(domain: str, first_name: str, last_name: str) -> str:
    """Generate guessed email patterns."""
    if not domain or not first_name:
        return ""
    guesses = [f"{first_name}@{domain}"]
    if last_name:
        guesses.extend(
            [
                f"{first_name}.{last_name}@{domain}",
                f"{first_name[0]}{last_name}@{domain}",
                f"{first_name}{last_name[0]}@{domain}",
            ]
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for guess in guesses:
        if guess not in seen:
            seen.add(guess)
            deduped.append(guess)
    return "; ".join(deduped)


def enrich_contact(job: dict[str, Any]) -> None:
    """Populate product leader and email fields for high-relevance jobs."""
    if job["relevance_score"] < 6:
        job["leader_name"] = "N/A"
        job["leader_linkedin_url"] = "N/A"
        job["leader_email"] = "N/A"
        job["email_source"] = "N/A"
        return

    leader_name, leader_url = find_product_leader(job["company"])
    if not leader_name or leader_name == "N/A" or not leader_url or leader_url == "N/A":
        job["leader_name"] = "N/A"
        job["leader_linkedin_url"] = "N/A"
        job["leader_email"] = "N/A"
        job["email_source"] = "N/A"
        return

    domain = find_company_domain(job["company"])
    first_name, last_name = split_name(leader_name)
    email, source = hunter_find_email(domain, first_name, last_name)
    if not email:
        guessed = guessed_emails(domain, first_name, last_name)
        email = guessed or "N/A"
        source = "(guessed)" if guessed else "N/A"

    job["leader_name"] = leader_name
    job["leader_linkedin_url"] = leader_url
    job["leader_email"] = email
    job["email_source"] = source


def create_excel(jobs: list[dict[str, Any]], output_file: Path) -> None:
    """Create required Excel tracker with styling and hyperlinks."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Job Tracker"

    headers = [
        "S.No",
        "Organization",
        "Job Title",
        "Location Group",
        "City",
        "Relevance Score",
        "Key JD Keywords (top 5-8)",
        "LinkedIn Job Link",
        "Product Leader (Name)",
        "Product Leader LinkedIn",
        "Product Leader (Email)",
        "Email Source",
    ]
    sorted_jobs = sorted(jobs, key=lambda item: item.get("relevance_score", 0), reverse=True)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for idx, job in enumerate(sorted_jobs, start=1):
        row = idx + 1
        row_values = [
            idx,
            job.get("company", ""),
            job.get("title", ""),
            job.get("location_group", ""),
            job.get("city", ""),
            job.get("relevance_score", ""),
            ", ".join(job.get("keywords", [])[:8]),
            "View Job" if job.get("url") else "N/A",
            job.get("leader_name", "N/A"),
            "View Profile" if job.get("leader_linkedin_url") not in {"", "N/A"} else "N/A",
            job.get("leader_email", "N/A"),
            job.get("email_source", "N/A"),
        ]
        for col_idx, value in enumerate(row_values, start=1):
            cell = ws.cell(row=row, column=col_idx, value=value)
            cell.border = border
            if col_idx == 7:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            else:
                cell.alignment = Alignment(vertical="top")

        if job.get("url"):
            link_cell = ws.cell(row=row, column=8)
            link_cell.hyperlink = job["url"]
            link_cell.font = LINK_STYLE

        if job.get("leader_linkedin_url") and job["leader_linkedin_url"] != "N/A":
            profile_cell = ws.cell(row=row, column=10)
            profile_cell.hyperlink = job["leader_linkedin_url"]
            profile_cell.font = LINK_STYLE

    widths = [6, 26, 36, 16, 24, 15, 40, 22, 25, 24, 34, 18]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(sorted_jobs) + 1}"

    score_range = f"F2:F{len(sorted_jobs) + 1}"
    green_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
    yellow_fill = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")
    red_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
    ws.conditional_formatting.add(score_range, CellIsRule(operator="greaterThanOrEqual", formula=["8"], fill=green_fill))
    ws.conditional_formatting.add(score_range, CellIsRule(operator="between", formula=["5", "7"], fill=yellow_fill))
    ws.conditional_formatting.add(score_range, CellIsRule(operator="lessThanOrEqual", formula=["4"], fill=red_fill))

    output_file.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_file)


def write_summary(
    scored_jobs: list[dict[str, Any]],
    filtered_jobs: list[dict[str, Any]],
    skipped_seen: list[dict[str, str]],
    blocked_locations: list[str],
) -> None:
    """Write summary.md at repo root."""
    grouped: dict[str, list[dict[str, Any]]] = {cfg["name"]: [] for cfg in LOCATION_CONFIGS}
    for job in scored_jobs:
        grouped.setdefault(job["location_group"], []).append(job)

    lines = [
        "## Next step: Generate resumes for selected jobs",
        "Review the Excel tracker and note the S.No values. Then run:",
        "```",
        "./generate_selected.sh 1 3 5",
        "```",
        "",
        f"# Job scouting summary - {TODAY}",
        "",
        "## New jobs",
    ]

    for cfg in LOCATION_CONFIGS:
        loc = cfg["name"]
        jobs = sorted(grouped.get(loc, []), key=lambda item: item.get("relevance_score", 0), reverse=True)
        lines.append(f"### {loc}")
        if not jobs:
            lines.append("No new scored jobs.")
        else:
            for job in jobs:
                lines.append(
                    f"- **{job['title']}** at {job['company']} "
                    f"(Score: {job['relevance_score']}) - {job.get('city', '')}"
                )
        lines.append("")

    lines.append("## Filtered Out")
    if filtered_jobs:
        for job in filtered_jobs:
            lines.append(f"- **{job['title']}** at {job['company']} - {job['exclude_reason']}")
    else:
        lines.append("None.")
    lines.append("")

    lines.append("## Skipped (already seen)")
    if skipped_seen:
        for item in skipped_seen:
            lines.append(f"- Skipped (seen on {item['date']}): {item['title']} at {item['company']}")
    else:
        lines.append("None.")
    lines.append("")

    if blocked_locations:
        lines.append("## Notes")
        lines.append(
            "LinkedIn returned empty/blocked results for: "
            + ", ".join(blocked_locations)
            + "."
        )
        lines.append("")

    with SUMMARY_PATH.open("w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")


def main() -> None:
    print(f"Running job scouting for {TODAY}")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    candidate_profile = load_candidate_profile()
    print(
        "Loaded candidate profile:",
        clean_text(candidate_profile.get("first_name", "")),
        clean_text(candidate_profile.get("last_name", "")),
    )

    seen_jobs = load_seen_jobs(TODAY)
    print(f"Loaded {len(seen_jobs)} seen jobs after 14-day pruning")

    jobs_by_location: dict[str, list[dict[str, Any]]] = {}
    skipped_seen_all: list[dict[str, str]] = []
    blocked_locations: list[str] = []

    for cfg in LOCATION_CONFIGS:
        loc_name = cfg["name"]
        print(f"\nSearching {loc_name}...")
        loc_jobs, loc_skipped, blocked = search_location_jobs(cfg, seen_jobs)
        jobs_by_location[loc_name] = loc_jobs
        skipped_seen_all.extend(loc_skipped)
        if blocked:
            blocked_locations.append(loc_name)
        print(f"{loc_name}: {len(loc_jobs)} new jobs, {len(loc_skipped)} skipped seen jobs")

    all_new_jobs = [job for jobs in jobs_by_location.values() for job in jobs]
    print(f"\nTotal new jobs after dedup/caps: {len(all_new_jobs)}")

    filtered_jobs: list[dict[str, Any]] = []
    scored_jobs: list[dict[str, Any]] = []

    for idx, job in enumerate(all_new_jobs, start=1):
        print(f"Fetching JD {idx}/{len(all_new_jobs)} for {job['title']} at {job['company']}")
        jd = fetch_job_description(job["job_id"])
        jd_text = jd["jd_text"] or f"{job['title']} at {job['company']}"
        keywords = jd["keywords"] or extract_keywords(jd_text)

        is_excluded, reason = exclusion_reason(job["company"], jd_text)
        if is_excluded:
            filtered_jobs.append(
                {
                    **job,
                    "exclude_reason": reason,
                    "keywords": keywords,
                }
            )
            print(f"  Excluded: {reason}")
            time.sleep(0.6)
            continue

        score, score_reasons = compute_relevance_score(jd_text)
        enriched = {
            **job,
            "relevance_score": score,
            "score_reasons": score_reasons,
            "keywords": keywords,
            "responsibilities": jd["responsibilities"],
            "qualifications": jd["qualifications"],
            "jd_text": jd_text,
            "leader_name": "N/A",
            "leader_linkedin_url": "N/A",
            "leader_email": "N/A",
            "email_source": "N/A",
        }
        scored_jobs.append(enriched)
        print(f"  Score {score} | keywords: {', '.join(keywords[:5])}")
        time.sleep(0.6)

    for idx, job in enumerate(scored_jobs, start=1):
        if job["relevance_score"] < 6:
            continue
        print(f"Enriching leader/email {idx}/{len(scored_jobs)}: {job['company']} ({job['relevance_score']})")
        enrich_contact(job)
        time.sleep(0.7)

    excel_path = OUTPUT_DIR / f"job_tracker_{TODAY}.xlsx"
    create_excel(scored_jobs, excel_path)
    print(f"Excel created at {excel_path}")

    for job in all_new_jobs:
        seen_jobs[job["job_id"]] = {
            "date": TODAY,
            "company": clean_text(job.get("company", "Unknown")) or "Unknown",
        }
    with SEEN_JOBS_PATH.open("w", encoding="utf-8") as f:
        json.dump(seen_jobs, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"Updated {SEEN_JOBS_PATH.name} with {len(seen_jobs)} entries")

    write_summary(scored_jobs, filtered_jobs, skipped_seen_all, blocked_locations)
    print(f"Summary written to {SUMMARY_PATH}")

    print("\nCompleted.")


if __name__ == "__main__":
    main()
