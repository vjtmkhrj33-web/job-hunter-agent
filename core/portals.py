import html as html_lib
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
TOOLS_DIR = BASE_DIR / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import posting_guard  # noqa: E402
from core import salary  # noqa: E402
from fetch_page import fetch_with_urllib, strip_tags as fp_strip_tags  # noqa: E402
from job_key import make_key  # noqa: E402
from page_decode import decode_page  # noqa: E402
from rank_state import STATE as SEEN_STATE_PATH, TRACKER as TRACKER_PATH, band, overall_score, save_state, tracker_pairs  # noqa: E402
from robots_check import gate as robots_gate  # noqa: E402
from scrape_state import select as scrape_select  # noqa: E402

LINKEDIN_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LINKEDIN_DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting"
FREEHIRE_BASE_URL = os.environ.get("FREEHIRE_API_URL", "https://freehire.me").strip().rstrip("/") or "https://freehire.me"

LINKEDIN_UA = "Mozilla/5.0 (compatible; linkedin-search-cli/1.0)"
FREEHIRE_UA = "ai-job-search-dev/ai-job-search/1.0 (freehire-search)"

COMPANY_DISPLAY_MAP = {
    "razorpaysoftwareprivatelimited": "Razorpay",
    "razorpay software private limited": "Razorpay",
    "currenciesdirect": "Redpin (Currencies Direct)",
    "gokwik commerce solutions pvt. ltd.": "GoKwik",
    "converse placement services india private limited": "Converse Placement Services",
    "societe generale global solution centre": "Societe Generale",
}

KNOWN_GREENHOUSE_DOMAIN_BOARDS = {
    "stripe.com": "stripe",
    "careers.godaddy": "godaddy",
    "godaddy.com": "godaddy",
    "careers.airbnb.com": "airbnb",
    "careers.coinbase.com": "coinbase",
    "razorpay.com": "razorpaysoftwareprivatelimited",
}


def normalize_company_display(raw: str) -> str:
    """Turn ATS company slugs (e.g. razorpaysoftwareprivatelimited) into clean company names."""
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in COMPANY_DISPLAY_MAP:
        return COMPANY_DISPLAY_MAP[low]
    # Un-slug single lowercase run ending in legal words if present
    if " " not in s and low.endswith("privatelimited"):
        base = re.sub(r"(?:software)?privatelimited$", "", s, flags=re.I).strip()
        if base:
            return base.title()
    return s


def _company_search_term(raw: str) -> str:
    """Clean company name for LinkedIn People Search queries."""
    clean = normalize_company_display(raw)
    clean = re.sub(
        r"\b(?:private\s+limited|pvt\.?\s*ltd\.?|limited|ltd\.?|inc\.?|llc|corp\.?|global\s+solution\s+centre)\b",
        "",
        clean,
        flags=re.I,
    )
    return re.sub(r"\s+", " ", clean).strip(" ,.-") or clean


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Validate http(s) URL and block loopback/private/link-local hosts (SSRF guard)."""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except Exception:
        return False, "Invalid URL syntax"
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False, "URL must start with http:// or https://"
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return False, "Localhost/loopback URLs are blocked"
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False, "Private or reserved IP targets are blocked"
    except ValueError:
        try:
            addrs = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
            for addr in addrs:
                ip_str = addr[4][0].split("%")[0]
                ip = ipaddress.ip_address(ip_str)
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    return False, f"Resolved host {hostname} points to a non-public IP"
        except socket.gaierror:
            # Let downstream HTTP request report DNS resolution error if offline
            pass
    return True, ""


def _http_get_with_retry(url: str, headers: dict, max_retries: int = 3, timeout: float = 12.0) -> tuple[int, str]:
    delay = 0.5
    last_err = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(5 * 1024 * 1024)
                return getattr(resp, "status", 200), decode_page(raw)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code == 404:
                return 404, ""
            if code == 429 or code >= 500:
                last_err = f"HTTP {code}: {exc.reason}"
                if attempt < max_retries:
                    time.sleep(min(delay, 3.0))
                    delay *= 2
                    continue
                return code, ""
            return code, decode_page(exc.read(1024 * 256))
        except Exception as exc:
            last_err = str(exc)
            if attempt < max_retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(last_err)
    raise RuntimeError(last_err or "HTTP request failed")


def _clean_fragment(fragment: str) -> str:
    cleaned, _ = posting_guard.clean_html(fragment)
    cleaned, _ = posting_guard.clean_text(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_linkedin_id(raw: str) -> str | None:
    s = (raw or "").strip()
    m = re.search(r"urn:li:jobPosting:(\d+)", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{6,}", s):
        return s
    try:
        parsed = urllib.parse.urlsplit(s if "://" in s else f"https://{s}")
        host = (parsed.hostname or "").lower()
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            pm = re.search(r"/jobs/view/(?:[^/]*-)?(\d{6,})/?", parsed.path)
            if pm:
                return pm.group(1)
    except Exception:
        pass
    sm = re.search(r"-(\d{6,})$", s)
    return sm.group(1) if sm else None


def normalize_freehire_slug(raw: str) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    if re.fullmatch(r"[a-z0-9][a-z0-9-]*", s, re.I):
        return s
    try:
        parsed = urllib.parse.urlsplit(s if "://" in s else f"https://{s}")
        host = (parsed.hostname or "").lower()
        fh_host = (urllib.parse.urlsplit(FREEHIRE_BASE_URL).hostname or "freehire.me").lower()
        if host == "freehire.me" or host.endswith(".freehire.me") or host == fh_host:
            pm = re.match(r"^/jobs/([a-z0-9][a-z0-9-]*)/?$", parsed.path, re.I)
            if pm:
                return pm.group(1)
    except Exception:
        pass
    return None


def parse_linkedin_cards(raw_html: str) -> list[dict]:
    results = []
    chunks = re.split(r'data-entity-urn="urn:li:jobPosting:', raw_html)[1:]
    for chunk in chunks:
        id_m = re.match(r"^(\d+)", chunk)
        if not id_m:
            continue
        job_id = id_m.group(1)
        link_m = re.search(r'class="base-card__full-link[^"]*"[^>]*href="([^"]+)"', chunk, re.I)
        url = html_lib.unescape(link_m.group(1)).split("?")[0] if link_m else f"https://www.linkedin.com/jobs/view/{job_id}"

        title = ""
        h3 = re.search(r'class="base-search-card__title"[^>]*>([\s\S]*?)</h3>', chunk, re.I)
        if h3:
            title = _clean_fragment(h3.group(1))
        if not title:
            sr = re.search(r'class="sr-only"[^>]*>([\s\S]*?)</span>', chunk, re.I)
            if sr:
                title = _clean_fragment(sr.group(1))
        if not title:
            continue

        company = None
        sub = re.search(r'class="base-search-card__subtitle"[^>]*>([\s\S]*?)</h4>', chunk, re.I)
        if sub:
            company = _clean_fragment(sub.group(1)) or None

        loc = re.search(r'class="job-search-card__location"[^>]*>([\s\S]*?)</span>', chunk, re.I)
        location = _clean_fragment(loc.group(1)) if loc else None

        dt = re.search(r'class="job-search-card__listdate[^"]*"[^>]*datetime="([^"]+)"', chunk, re.I)
        posted_date = dt.group(1)[:10] if dt else None

        results.append({
            "id": job_id,
            "title": title,
            "company": company or "Unknown Company",
            "location": location or "",
            "date": posted_date,
            "url": url,
            "portal": "linkedin-search",
            "source": "cli",
            "description": "",
        })
    return results


def search_linkedin(query: str, location: str = "Bengaluru, Karnataka, India", jobage_days: int = 14, remote: str | None = None, page: int = 1, limit: int = 20) -> dict:
    params = {}
    if query:
        params["keywords"] = query
    if location:
        params["location"] = location
    if jobage_days and 0 < jobage_days < 9999:
        params["f_TPR"] = f"r{jobage_days * 86400}"
    wt_map = {"onsite": "1", "on-site": "1", "remote": "2", "hybrid": "3"}
    if remote and remote.lower() in wt_map:
        params["f_WT"] = wt_map[remote.lower()]
    params["start"] = str(max(0, (page - 1) * 10))
    url = f"{LINKEDIN_SEARCH_URL}?{urllib.parse.urlencode(params)}"

    headers = {
        "User-Agent": LINKEDIN_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
    }
    try:
        code, raw_html = _http_get_with_retry(url, headers=headers, max_retries=2, timeout=12.0)
        if code != 200 or not raw_html:
            return {"results": [], "error": f"LinkedIn returned HTTP {code}"}
        cards = parse_linkedin_cards(raw_html)[:limit]
        return {"results": cards, "error": None}
    except Exception as exc:
        return {"results": [], "error": str(exc)}


def _extract_div_content(raw_html: str, class_name: str) -> str | None:
    pattern = re.compile(rf'<div[^>]*class="[^"]*{re.escape(class_name)}[^"]*"[^>]*>', re.I)
    m = pattern.search(raw_html)
    if not m:
        return None
    start = m.end()
    i = start
    depth = 1
    while depth > 0 and i < len(raw_html):
        next_open = raw_html.find("<div", i)
        next_close = raw_html.find("</div>", i)
        if next_close == -1:
            return None
        if next_open != -1 and next_open < next_close:
            depth += 1
            i = next_open + 4
        else:
            depth -= 1
            i = next_close + 6
    return raw_html[start : i - 6]


def fetch_linkedin_detail(job_id_or_url: str) -> dict:
    job_id = normalize_linkedin_id(job_id_or_url)
    if not job_id:
        return {"ok": False, "error": f"Could not parse LinkedIn job ID from {job_id_or_url!r}"}
    url = f"{LINKEDIN_DETAIL_URL}/{job_id}"
    headers = {
        "User-Agent": LINKEDIN_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
    }
    code, raw_html = _http_get_with_retry(url, headers=headers, max_retries=2, timeout=12.0)
    if code == 404 or not raw_html:
        return {"ok": False, "error": f"LinkedIn job posting not found (HTTP {code})"}

    title_m = re.search(r'class="(?:top-card-layout__title|topcard__title)[^"]*"[^>]*>([\s\S]*?)</h[12]>', raw_html, re.I)
    title = _clean_fragment(title_m.group(1)) if title_m else "(untitled)"

    org_m = re.search(r'class="topcard__org-name-link[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>', raw_html, re.I)
    company = _clean_fragment(org_m.group(2)) if org_m else ""
    if not company:
        org_alt = re.search(r'class="topcard__flavor"[^>]*>([\s\S]*?)</span>', raw_html, re.I)
        company = _clean_fragment(org_alt.group(1)) if org_alt else "Target Company"

    loc_m = re.search(r'class="topcard__flavor topcard__flavor--bullet"[^>]*>([\s\S]*?)</span>', raw_html, re.I)
    location = _clean_fragment(loc_m.group(1)) if loc_m else ""

    desc_start = re.search(r'class="(?:show-more-less-html__markup|description__text)', raw_html, re.I)
    topcard = raw_html[: desc_start.start()] if desc_start else raw_html
    is_active = not bool(re.search(r"closed-job__flavor|no longer accepting applications", topcard, re.I))

    desc_html = _extract_div_content(raw_html, "show-more-less-html__markup") or _extract_div_content(raw_html, "description__text") or ""
    cleaned_desc, findings = posting_guard.guard(desc_html or raw_html, "html")

    criteria = {}
    for cm in re.finditer(
        r'class="description__job-criteria-subheader"[^>]*>([\s\S]*?)</h3>[\s\S]*?class="description__job-criteria-text[^"]*"[^>]*>([\s\S]*?)</span>',
        raw_html,
        re.I,
    ):
        criteria[_clean_fragment(cm.group(1)).lower()] = _clean_fragment(cm.group(2))

    return {
        "ok": True,
        "id": job_id,
        "title": title,
        "company": company,
        "location": location,
        "url": f"https://www.linkedin.com/jobs/view/{job_id}",
        "portal": "linkedin-search",
        "is_active": is_active,
        "seniority": criteria.get("seniority level"),
        "employment_type": _normalize_employment_type(criteria.get("employment type")),
        "description": cleaned_desc,
        "guard_verdict": findings.get("verdict", "posting_guard: clean"),
        "guard_findings": findings,
    }


def _normalize_employment_type(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.lower()
    if "full" in s or "permanent" in s:
        return "full_time"
    if "part" in s:
        return "part_time"
    if "contract" in s or "fixed" in s:
        return "contract"
    if "freelance" in s:
        return "freelance"
    return None


def search_freehire(query: str, jobage_days: int = 14, limit: int = 25, countries: list[str] | None = None, regions: list[str] | None = None, work_mode: str | None = None) -> dict:
    params: list[tuple[str, str]] = [
        ("limit", str(limit)),
        ("offset", "0"),
        ("description_format", "text"),
    ]
    if query:
        params.append(("q", query))
    if jobage_days and 0 < jobage_days < 9999:
        params.append(("posted_within_days", str(jobage_days)))
    if work_mode:
        params.append(("work_mode", work_mode))
    for c in countries or []:
        if c:
            params.append(("countries", c))
    for r in regions or []:
        if r:
            params.append(("regions", r))

    url = f"{FREEHIRE_BASE_URL}/api/v1/agent/jobs/search?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": FREEHIRE_UA, "Accept": "application/json"}
    try:
        code, body = _http_get_with_retry(url, headers=headers, max_retries=2, timeout=12.0)
        if code != 200 or not body:
            return {"results": [], "error": f"Freehire returned HTTP {code}"}
        payload = json.loads(body)
        rows = payload.get("data") or []
        out = []
        for j in rows:
            raw_desc = j.get("description") or ""
            cleaned_desc, findings = posting_guard.guard(raw_desc, "auto") if raw_desc else ("", {"verdict": "posting_guard: clean"})
            posted_raw = j.get("posted_at") or ""
            posted_date = posted_raw[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", posted_raw) else None
            enr = j.get("enrichment") or {}
            out.append({
                "id": j.get("public_slug") or j.get("external_id") or "",
                "title": html_lib.unescape(j.get("title") or "").strip() or "(untitled)",
                "company": normalize_company_display(html_lib.unescape(j.get("company") or "").strip()) or "Unknown Company",
                "location": html_lib.unescape(j.get("location") or "").strip(),
                "date": posted_date,
                "url": j.get("url") or "",
                "portal": "freehire-search",
                "source": "cli",
                "work_mode": j.get("work_mode"),
                "employment_type": _normalize_employment_type(enr.get("employment_type")),
                "seniority": enr.get("seniority"),
                "skills": j.get("skills") or [],
                "description": cleaned_desc,
                "guard_verdict": findings.get("verdict", "posting_guard: clean"),
            })
        return {"results": out, "error": None}
    except Exception as exc:
        return {"results": [], "error": str(exc)}


def fetch_freehire_detail(slug_or_url: str) -> dict:
    slug = normalize_freehire_slug(slug_or_url)
    if not slug:
        return {"ok": False, "error": f"Could not parse Freehire slug from {slug_or_url!r}"}
    url = f"{FREEHIRE_BASE_URL}/api/v1/jobs/{urllib.parse.quote(slug)}"
    code, body = _http_get_with_retry(url, headers={"User-Agent": FREEHIRE_UA, "Accept": "application/json"}, max_retries=2, timeout=12.0)
    if code != 200 or not body:
        return {"ok": False, "error": f"Freehire job not found (HTTP {code})"}
    env = json.loads(body)
    j = env.get("data") or {}
    cleaned_desc, findings = posting_guard.guard(j.get("description") or "", "html")
    enr = j.get("enrichment") or {}
    return {
        "ok": True,
        "id": j.get("public_slug") or slug,
        "title": html_lib.unescape(j.get("title") or "").strip() or "(untitled)",
        "company": html_lib.unescape(j.get("company") or "").strip() or "Target Company",
        "location": html_lib.unescape(j.get("location") or "").strip(),
        "url": j.get("url") or f"{FREEHIRE_BASE_URL}/jobs/{slug}",
        "portal": "freehire-search",
        "is_active": True,
        "seniority": enr.get("seniority"),
        "employment_type": _normalize_employment_type(enr.get("employment_type")),
        "description": cleaned_desc,
        "guard_verdict": findings.get("verdict", "posting_guard: clean"),
        "guard_findings": findings,
    }


def extract_greenhouse_target(url: str) -> tuple[str, str] | None:
    """Return (board_token, job_id) for Greenhouse hosted or gh_jid-embedded URLs."""
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    qs = urllib.parse.parse_qs(parsed.query)
    if "greenhouse.io" in host:
        m = re.match(r"^/([^/]+)/jobs/(\d+)", parsed.path or "")
        if m:
            return m.group(1), m.group(2)
        tok = (qs.get("token") or qs.get("gh_jid") or [""])[0]
        board = (qs.get("for") or [""])[0]
        if tok and board and tok.isdigit():
            return board, tok
    gh_jid = (qs.get("gh_jid") or [""])[0]
    if gh_jid.isdigit():
        board = (qs.get("for") or [""])[0]
        if not board:
            for dom, b in KNOWN_GREENHOUSE_DOMAIN_BOARDS.items():
                if host == dom or host.endswith("." + dom):
                    board = b
                    break
        if board:
            return board, gh_jid
    return None


def fetch_greenhouse_detail(board: str, job_id: str, original_url: str) -> dict:
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(board)}/jobs/{urllib.parse.quote(job_id)}"
    code, body = _http_get_with_retry(api_url, headers={"User-Agent": FREEHIRE_UA, "Accept": "application/json"}, max_retries=2, timeout=12.0)
    if code == 404:
        return {"ok": False, "is_active": False, "error": f"Posting appears closed or expired at Greenhouse (HTTP 404) for {board}/{job_id}."}
    if code != 200 or not body:
        return {"ok": False, "error": f"Greenhouse API returned HTTP {code}"}
    j = json.loads(body)
    raw_content = html_lib.unescape(j.get("content") or "")
    cleaned_desc, findings = posting_guard.guard(raw_content, "html")
    loc = ((j.get("location") or {}).get("name") or "").strip()
    title = html_lib.unescape(j.get("title") or "").strip() or "(untitled)"
    comp = normalize_company_display(j.get("company_name") or board)
    return {
        "ok": True,
        "id": str(j.get("id") or job_id),
        "title": title,
        "company": comp,
        "location": loc,
        "url": j.get("absolute_url") or original_url,
        "portal": "greenhouse-api",
        "is_active": True,
        "description": cleaned_desc[:18000],
        "guard_verdict": findings.get("verdict", "posting_guard: clean"),
        "guard_findings": findings,
    }


def extract_lever_target(url: str) -> tuple[str, str] | None:
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host == "jobs.lever.co" or host.endswith(".lever.co"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f-]{8,}", parts[1], re.I):
            return parts[0], parts[1]
    return None


def fetch_lever_detail(board: str, job_id: str, original_url: str) -> dict:
    api_url = f"https://api.lever.co/v0/postings/{urllib.parse.quote(board)}/{urllib.parse.quote(job_id)}"
    code, body = _http_get_with_retry(api_url, headers={"User-Agent": FREEHIRE_UA, "Accept": "application/json"}, max_retries=2, timeout=12.0)
    if code == 404:
        return {"ok": False, "is_active": False, "error": "Posting appears closed or expired at Lever (HTTP 404)."}
    if code != 200 or not body:
        return {"ok": False, "error": f"Lever API returned HTTP {code}"}
    j = json.loads(body)
    blocks = [j.get("description") or ""]
    for lst in j.get("lists") or []:
        blocks.append(f"<h3>{html_lib.escape(lst.get('text') or '')}</h3>{lst.get('content') or ''}")
    blocks.append(j.get("additional") or "")
    cleaned_desc, findings = posting_guard.guard("\n".join(blocks), "html")
    cats = j.get("categories") or {}
    return {
        "ok": True,
        "id": str(j.get("id") or job_id),
        "title": html_lib.unescape(j.get("text") or "").strip() or "(untitled)",
        "company": normalize_company_display(board),
        "location": (cats.get("location") or "").strip(),
        "url": j.get("hostedUrl") or original_url,
        "portal": "lever-api",
        "is_active": True,
        "description": cleaned_desc[:18000],
        "guard_verdict": findings.get("verdict", "posting_guard: clean"),
        "guard_findings": findings,
    }


def extract_ashby_target(url: str) -> tuple[str, str] | None:
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host == "jobs.ashbyhq.com" or host.endswith(".ashbyhq.com"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            return parts[0], parts[1]
    return None


def fetch_ashby_detail(board: str, job_id: str, original_url: str) -> dict:
    api_url = f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(board)}"
    code, body = _http_get_with_retry(api_url, headers={"User-Agent": FREEHIRE_UA, "Accept": "application/json"}, max_retries=2, timeout=12.0)
    if code != 200 or not body:
        return {"ok": False, "error": f"Ashby API returned HTTP {code}"}
    payload = json.loads(body)
    match = None
    for j in payload.get("jobs") or []:
        if str(j.get("id") or "") == job_id or job_id in (j.get("jobUrl") or ""):
            match = j
            break
    if not match:
        return {"ok": False, "is_active": False, "error": "Posting appears closed or not listed on Ashby board."}
    raw_desc = match.get("descriptionHtml") or match.get("descriptionPlain") or ""
    fmt = "html" if match.get("descriptionHtml") else "text"
    cleaned_desc, findings = posting_guard.guard(raw_desc, fmt)
    return {
        "ok": True,
        "id": str(match.get("id") or job_id),
        "title": html_lib.unescape(match.get("title") or "").strip() or "(untitled)",
        "company": normalize_company_display(board),
        "location": (match.get("location") or "").strip(),
        "url": match.get("jobUrl") or original_url,
        "portal": "ashby-api",
        "is_active": True,
        "description": cleaned_desc[:18000],
        "guard_verdict": findings.get("verdict", "posting_guard: clean"),
        "guard_findings": findings,
    }


def fetch_and_guard_url(url: str) -> dict:
    """Fetch an arbitrary posting URL cleanly via portal/ATS JSON handler or fetch_page + posting_guard."""
    target = (url or "").strip()
    if not target:
        return {"ok": False, "error": "URL is required"}
    ok, reason = is_safe_public_url(target)
    if not ok:
        return {"ok": False, "error": reason}

    if normalize_linkedin_id(target):
        res = fetch_linkedin_detail(target)
        if res.get("ok"):
            return res

    if normalize_freehire_slug(target):
        res = fetch_freehire_detail(target)
        if res.get("ok"):
            return res

    gh = extract_greenhouse_target(target)
    if gh:
        res = fetch_greenhouse_detail(gh[0], gh[1], target)
        if res.get("ok") or res.get("is_active") is False:
            return res

    lv = extract_lever_target(target)
    if lv:
        res = fetch_lever_detail(lv[0], lv[1], target)
        if res.get("ok") or res.get("is_active") is False:
            return res

    ab = extract_ashby_target(target)
    if ab:
        res = fetch_ashby_detail(ab[0], ab[1], target)
        if res.get("ok") or res.get("is_active") is False:
            return res

    # Generic career page / ATS fetch respecting robots_check + fetch_page + posting_guard
    try:
        rc, robots_msg = robots_gate(target)
        if rc != 0:
            return {"ok": False, "error": f"Refused by site robots.txt policy ({robots_msg}). Please paste the JD text manually."}

        fd, tmp_name = tempfile.mkstemp(prefix="job_fetch_", suffix=".html")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            current = target
            code = 0
            for _ in range(5):
                code, loc = fetch_with_urllib(current, tmp_path, timeout=20.0)
                if code in (301, 302, 303, 307, 308) and loc:
                    next_url = urllib.parse.urljoin(current, loc)
                    ok_next, reason_next = is_safe_public_url(next_url)
                    if not ok_next:
                        return {"ok": False, "error": f"Redirect blocked: {reason_next}"}
                    rc_next, msg_next = robots_gate(next_url)
                    if rc_next != 0:
                        return {"ok": False, "error": f"Redirect refused by robots.txt ({msg_next})"}
                    current = next_url
                    continue
                break

            if code >= 400 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
                return {"ok": False, "error": f"Target returned HTTP {code}. Paste the JD text directly instead."}

            raw_bytes = tmp_path.read_bytes()
            raw_html = decode_page(raw_bytes)
        finally:
            tmp_path.unlink(missing_ok=True)

        # Extract <title> or <h1> hint
        title_m = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", raw_html, re.I) or re.search(r"<title[^>]*>([\s\S]*?)</title>", raw_html, re.I)
        guessed_title = _clean_fragment(title_m.group(1))[:120] if title_m else ""
        cleaned_text, findings = posting_guard.guard(raw_html, "html")

        # Try extracting company from domain if unknown
        host = (urllib.parse.urlsplit(target).hostname or "").lower()
        guessed_company = ""
        if "greenhouse.io" in host or "lever.co" in host or "ashbyhq.com" in host:
            parts = [p for p in urllib.parse.urlsplit(target).path.split("/") if p]
            if parts:
                guessed_company = parts[0].replace("-", " ").title()
        else:
            dom = host.replace("careers.", "").replace("jobs.", "").replace("www.", "").split(".")[0]
            if dom:
                guessed_company = dom.title()

        return {
            "ok": True,
            "id": "",
            "title": guessed_title,
            "company": guessed_company,
            "location": "",
            "url": target,
            "portal": "web-fetch",
            "is_active": True,
            "description": cleaned_text[:18000],
            "guard_verdict": findings.get("verdict", "posting_guard: clean"),
            "guard_findings": findings,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Fetch failed: {exc}"}


def build_referral_links(company: str, title: str) -> dict:
    comp = _company_search_term(company or "")
    cleaned_title = re.sub(r"[,/|–—()]+", " ", title or "Product Manager")
    role_kw = " ".join(cleaned_title.split()[:4])
    rec_q = urllib.parse.quote(f"{comp} recruiter".strip())
    peer_q = urllib.parse.quote(f"{comp} {role_kw}".strip())
    return {
        "recruiter_search_url": f"https://www.linkedin.com/search/results/people/?keywords={rec_q}&origin=GLOBAL_SEARCH_HEADER",
        "peer_search_url": f"https://www.linkedin.com/search/results/people/?keywords={peer_q}&origin=GLOBAL_SEARCH_HEADER",
    }


def load_seen_state() -> tuple[dict, dict]:
    if not SEEN_STATE_PATH.exists():
        SEEN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        doc = {"seen": {}}
        save_state(SEEN_STATE_PATH, doc)
        return doc, doc["seen"]
    doc = json.loads(SEEN_STATE_PATH.read_text(encoding="utf-8"))
    seen = doc.get("seen") if isinstance(doc, dict) and "seen" in doc else doc
    if not isinstance(seen, dict):
        doc = {"seen": {}}
        seen = doc["seen"]
    return doc, seen


def store_scraped_jobs(hits: list[dict]) -> dict:
    """Deduplicate against seen_jobs.json and tracker.csv using tools/scrape_state & job_key."""
    doc, seen = load_seen_state()
    excluded = tracker_pairs(TRACKER_PATH)
    selected, counts = scrape_select(hits, seen, excluded, strict=False)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    added_keys = []

    for job in selected:
        key = make_key(job["company"], job["title"], job["url"])
        if key in seen:
            continue
        entry = {
            "title": job["title"],
            "company": job["company"],
            "url": job["url"],
            "location": job.get("location") or "",
            "first_seen": today_iso,
            "posted_date": job.get("date") or job.get("posted_date"),
            "deadline": job.get("deadline"),
            "employment_type": job.get("employment_type"),
            "fit": job.get("fit") or "medium",
            "status": job.get("status") or "new",
            "portal": job.get("portal") or "websearch",
            "source": job.get("source") or "cli",
        }
        if job.get("guard_verdict"):
            gv = job["guard_verdict"].strip()
            if gv.lower().startswith("posting_guard:"):
                gv = gv[len("posting_guard:"):].strip()
            entry["guard"] = "clean" if gv.lower().startswith("clean") else gv[:200]
        if job.get("description"):
            entry["description_excerpt"] = job["description"][:2500]
        sal = salary.estimate_market_salary(job["company"], job["title"], job.get("location") or "", job.get("description") or "")
        entry["salary_benchmark"] = {
            "avg_display": sal["avg_display"],
            "range_display": sal["range_display"],
            "stated_in_jd": sal["stated_in_jd"],
            "tier_label": sal["tier_label"],
            "split_note": sal["split_note"],
            "expectation_fit": sal["expectation_fit"],
            "source_basis": sal["source_basis"],
            "region": sal["region"],
            "approx_usd_k": sal["approx_usd_k"],
        }
        seen[key] = entry
        added_keys.append(key)

    if added_keys:
        SEEN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        save_state(SEEN_STATE_PATH, doc)

    return {
        "added_count": len(added_keys),
        "added_keys": added_keys,
        "counts": counts,
    }


def record_rank_scores(results: list[dict]) -> dict:
    """Persist ranked scores into seen_jobs.json using rank_state weights/bands."""
    doc, seen = load_seen_state()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    updated = []
    for res in results:
        key = res.get("key")
        entry = seen.get(key)
        if not entry:
            continue
        if res.get("status") == "expired":
            entry["status"] = "expired"
            updated.append({"key": key, "status": "expired"})
            continue
        scores = res.get("scores") or {}
        total = overall_score(scores)
        verdict_label = band(total)
        entry["status"] = "ranked"
        entry["rank_score"] = total
        entry["rank_verdict"] = verdict_label
        entry["rank_date"] = today_iso
        entry["location_verdict"] = res.get("location_verdict") or "PASS"
        entry["language_gate"] = res.get("language_gate") or "PASS"
        if res.get("language_note") and entry["language_gate"] != "PASS":
            entry["language_note"] = res["language_note"]
        else:
            entry.pop("language_note", None)
        if isinstance(res.get("strengths"), list):
            entry["strengths"] = [str(s) for s in res["strengths"]][:3]
        if isinstance(res.get("gaps"), list):
            entry["gaps"] = [str(g) for g in res["gaps"]][:3]
        if res.get("guard"):
            gv = str(res["guard"]).strip()
            if gv.lower().startswith("posting_guard:"):
                gv = gv[len("posting_guard:"):].strip()
            entry["guard"] = "clean" if gv.lower().startswith("clean") else gv[:200]
        updated.append({"key": key, "score": total, "verdict": verdict_label})

    if updated:
        save_state(SEEN_STATE_PATH, doc)
    return {"updated_count": len(updated), "updated": updated}


# ---------------------------------------------------------------------------
# FRESH-24H MULTI-ATS SCRAPER
# Strategy: for every target platform we build a 24-hour-filtered URL using
# the platform's own native search interface (not Google) so we always get
# the freshest listings without needing an API key.
# ---------------------------------------------------------------------------

FRESH_JOBS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Default PM search terms + locations for Avijit
_DEFAULT_QUERIES = [
    "Senior Product Manager payments",
    "Product Manager fintech acquiring",
    "AI Product Manager",
    "Product Manager settlement",
]
_DEFAULT_LOCATIONS_INDIA = ["Bangalore", "Bengaluru", "India"]


def _safe_get(url: str, timeout: int = 12) -> str:
    """Lightweight HTTP GET returning body text or empty string on failure."""
    try:
        ok, safe_msg = is_safe_public_url(url)
        if not ok:
            return ""
        req = urllib.request.Request(url, headers={"User-Agent": FRESH_JOBS_UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(200_000)
            charset = "utf-8"
            ct = resp.headers.get("Content-Type", "")
            m = re.search(r"charset=([^\s;]+)", ct)
            if m:
                charset = m.group(1)
            return raw.decode(charset, errors="replace")
    except Exception:
        return ""


def _extract_jobs_from_html(html: str, source_url: str, portal: str) -> list[dict]:
    """
    Generic parser: pulls (title, company, location, url) tuples from raw HTML.
    Works across Lever / Ashby / Greenhouse / SmartRecruiters / Glassdoor job-list pages.
    """
    jobs: list[dict] = []
    seen = set()

    # Pattern 1: <a href="...">Job Title</a> near location text  (Lever, Ashby)
    link_re = re.compile(
        r"<a[^>]+href=[\"'][^\"']+[\"'][^>]*>\s*([^<]{5,120})\s*</a>",
        re.I,
    )
    for m in link_re.finditer(html):
        href, text = m.group(1).strip(), m.group(2).strip()
        text = re.sub(r"\s+", " ", text)
        if any(kw in text.lower() for kw in [
            "product manager", "product owner", "pm ", "fintech", "payments",
            "acquiring", "settlement", "senior pm",
        ]):
            key = href.rstrip("/")
            if key not in seen:
                seen.add(key)
                jobs.append({
                    "title": text,
                    "company": "",
                    "location": "",
                    "url": href,
                    "portal": portal,
                    "source": "fresh-24h",
                })

    # Pattern 2: JSON-LD structured data  (Greenhouse, Workday)

    for m in json_ld_re.finditer(html):
        try:
            obj = json.loads(m.group(1))
            items = obj if isinstance(obj, list) else [obj]
            for item in items:
                if item.get("@type") in ("JobPosting", "jobPosting"):
                    title = item.get("title", "")
                    company = (item.get("hiringOrganization") or {}).get("name", "")
                    loc_obj = item.get("jobLocation") or {}
                    loc_addr = loc_obj.get("address") or {}
                    location = loc_addr.get("addressLocality", "") + " " + loc_addr.get("addressRegion", "")
                    url = item.get("url", source_url)
                    if title and url not in seen:
                        seen.add(url)
                        jobs.append({
                            "title": title.strip(),
                            "company": company.strip(),
                            "location": location.strip(),
                            "url": url,
                            "portal": portal,
                            "source": "fresh-24h",
                        })
        except Exception:
            pass

    return jobs


def _search_lever(query: str, location: str = "Bangalore") -> list[dict]:
    """Scrape Lever job board API for recent PM postings."""
    jobs = []
    # Lever hosts company-specific boards; we search a curated list of target companies
    target_companies = [
        "razorpay", "stripe", "square", "adyen", "checkout", "klarna",
        "airwallex", "nium", "juspay", "paytm", "phonepe",
    ]
    q_lower = query.lower()
    for slug in target_companies:
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json&team=product"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": FRESH_JOBS_UA})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(500_000))
                if isinstance(data, list):
                    for p in data:
                        title = p.get("text", "")
                        job_loc = p.get("categories", {}).get("location", "")
                        if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                            if not location or location.lower() in job_loc.lower() or "remote" in job_loc.lower() or "india" in job_loc.lower():
                                jobs.append({
                                    "title": title,
                                    "company": slug.title(),
                                    "location": job_loc,
                                    "url": p.get("hostedUrl", f"https://jobs.lever.co/{slug}"),
                                    "portal": "lever",
                                    "source": "fresh-24h",
                                    "posted_at": p.get("createdAt"),
                                })
        except Exception:
            pass
    return jobs


def _search_ashby(query: str, location: str = "Bangalore") -> list[dict]:
    """Scrape Ashby HQ job board API for PM postings at target fintech companies."""
    jobs = []
    target_slugs = [
        "stripe", "nium", "airwallex", "brex", "mercury", "unit",
        "modern-treasury", "column", "increase", "moov",
    ]
    for slug in target_slugs:
        url = f"https://jobs.ashbyhq.com/api/non-user-graphql"
        payload = json.dumps({
            "operationName": "ApiJobBoardWithTeams",
            "variables": {"organizationHostedJobsPageName": slug},
            "query": "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) { jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) { jobPostings { id title locationName ... } } }"
        }).encode()
        try:
            req = urllib.request.Request(
                url, data=payload,
                headers={"User-Agent": FRESH_JOBS_UA, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(500_000))
                postings = (
                    (data.get("data") or {})
                    .get("jobBoard") or {}
                ).get("jobPostings") or []
                for p in postings:
                    title = p.get("title", "")
                    job_loc = p.get("locationName", "")
                    if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                        jobs.append({
                            "title": title,
                            "company": slug.title(),
                            "location": job_loc,
                            "url": f"https://jobs.ashbyhq.com/{slug}/{p.get('id', '')}",
                            "portal": "ashby",
                            "source": "fresh-24h",
                        })
        except Exception:
            pass
    return jobs


def _search_greenhouse(query: str, location: str = "Bangalore") -> list[dict]:
    """Query Greenhouse Harvest API for target fintech company PM jobs."""
    jobs = []
    target_boards = ["razorpaysoftwareprivatelimited", "stripe", "adyen", "paypal", "worldpay"]
    for board in target_boards:
        url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": FRESH_JOBS_UA})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(500_000))
                for job in data.get("jobs", []):
                    title = job.get("title", "")
                    job_loc = job.get("location", {}).get("name", "")
                    if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                        jobs.append({
                            "title": title,
                            "company": normalize_company_display(board),
                            "location": job_loc,
                            "url": job.get("absolute_url", ""),
                            "portal": "greenhouse",
                            "source": "fresh-24h",
                        })
        except Exception:
            pass
    return jobs


def _search_smartrecruiters(query: str, location: str = "India") -> list[dict]:
    """
    SmartRecruiters public job search API (no auth needed).
    Docs: https://dev.smartrecruiters.com/customer-api/live-jobs-feed/
    """
    jobs = []
    params = {
        "q": query,
        "country": "in",
        "limit": "30",
    }
    url = "https://api.smartrecruiters.com/v1/companies/*/postings?" + urllib.parse.urlencode(params)
    # Also try direct company search endpoint
    search_url = (
        "https://api.smartrecruiters.com/v1/companies/universal/postings"
        f"?q={urllib.parse.quote(query)}&country=in&limit=30"
    )
    for u in [search_url]:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": FRESH_JOBS_UA, "X-SmartToken": ""})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(500_000))
                for job in data.get("content", []):
                    title = job.get("name", "")
                    if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                        loc = (job.get("location") or {})
                        location_str = loc.get("city", "") + " " + loc.get("country", "")
                        jobs.append({
                            "title": title,
                            "company": (job.get("company") or {}).get("name", ""),
                            "location": location_str.strip(),
                            "url": f"https://jobs.smartrecruiters.com/{(job.get('company') or {}).get('identifier', '')}/{job.get('id', '')}",
                            "portal": "smartrecruiters",
                            "source": "fresh-24h",
                        })
        except Exception:
            pass
    return jobs


def _search_workday(query: str, location: str = "India") -> list[dict]:
    """
    Workday public job search — hits known large fintech/bank Workday tenants.
    Workday has no universal public API; we query company-specific tenant APIs.
    """
    jobs = []
    tenants = [
        # (tenant_id, company_display_name)
        ("jpmorgan", "J.P. Morgan"),
        ("mastercard", "Mastercard"),
        ("americanexpress", "American Express"),
        ("goldmansachs", "Goldman Sachs"),
        ("paypal", "PayPal"),
        ("visa", "Visa"),
    ]
    for tenant, company_name in tenants:
        url = (
            f"https://{tenant}.wd5.myworkdayjobs.com/wday/cxs/{tenant}/External_Career_Site/jobs"
        )
        payload = json.dumps({
            "appliedFacets": {},
            "limit": 20,
            "offset": 0,
            "searchText": query,
        }).encode()
        try:
            req = urllib.request.Request(
                url, data=payload,
                headers={
                    "User-Agent": FRESH_JOBS_UA,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read(500_000))
                for job in data.get("jobPostings", []):
                    title = job.get("title", "")
                    if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                        jobs.append({
                            "title": title,
                            "company": company_name,
                            "location": job.get("locationsText", location),
                            "url": "https://" + tenant + ".wd5.myworkdayjobs.com" + job.get("externalPath", ""),
                            "portal": "workday",
                            "source": "fresh-24h",
                        })
        except Exception:
            pass
    return jobs


def _search_glassdoor(query: str, location: str = "India") -> list[dict]:
    """
    Glassdoor job search via their public jobs listing page (HTML scrape).
    Filters to past 1 day (fromAge=1) in the URL.
    """
    jobs = []
    encoded_q = urllib.parse.quote_plus(query)
    encoded_loc = urllib.parse.quote_plus(location)
    url = (
        f"https://www.glassdoor.com/Job/jobs.htm"
        f"?sc.keyword={encoded_q}&locT=N&locId=0&locKeyword={encoded_loc}"
        f"&fromAge=1&jobType=fulltime"
    )
    html = _safe_get(url)
    if html:
        # Glassdoor embeds job data in window.reactInitialState or JSON-LD
        # Try JSON-LD first
        jobs.extend(_extract_jobs_from_html(html, url, "glassdoor"))
        # Also try window.__reactInitialState__ embedded JSON
        m = re.search(r'window\.reactInitialState\s*=\s*(\{.*?\});\s*</script>', html, re.S)
        if m:
            try:
                state = json.loads(m.group(1))
                job_list = state.get("jobListingsModel", {}).get("jobListings", [])
                for item in job_list:
                    jlv = item.get("jobview", {})
                    title = (jlv.get("job") or {}).get("jobTitleText", "")
                    if title and any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                        jobs.append({
                            "title": title,
                            "company": (jlv.get("employer") or {}).get("shortName", ""),
                            "location": (jlv.get("job") or {}).get("jobLocation", ""),
                            "url": "https://www.glassdoor.com/job-listing/?" + str(jlv.get("job", {}).get("listingId", "")),
                            "portal": "glassdoor",
                            "source": "fresh-24h",
                        })
            except Exception:
                pass
    return jobs


def _search_workable(query: str, location: str = "India") -> list[dict]:
    """
    Workable jobs API: https://www.workable.com/api/jobs — public, no auth.
    """
    jobs = []
    url = (
        "https://www.workable.com/api/jobs"
        f"?query={urllib.parse.quote_plus(query)}&location={urllib.parse.quote_plus(location)}"
        "&remote=false&page=1&limit=30"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": FRESH_JOBS_UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read(500_000))
            for job in data.get("results", []):
                title = job.get("title", "")
                if any(kw in title.lower() for kw in ["product manager", "pm", "product owner"]):
                    jobs.append({
                        "title": title,
                        "company": job.get("company", {}).get("name", ""),
                        "location": job.get("location", {}).get("city", "") + " " + job.get("location", {}).get("country", ""),
                        "url": job.get("url", ""),
                        "portal": "workable",
                        "source": "fresh-24h",
                    })
    except Exception:
        pass
    return jobs


def _search_jazzhr(query: str) -> list[dict]:
    """JazzHR — search through Freehire aggregator (which indexes JazzHR boards)."""
    result = search_freehire(query, jobage_days=1, limit=20, countries=["IN"])
    for j in result.get("results", []):
        j["portal"] = "jazzhr-via-freehire"
        j["source"] = "fresh-24h"
    return result.get("results", [])


def _search_icims(query: str, location: str = "India") -> list[dict]:
    """
    iCIMS — no universal public API. We fetch the iCIMS jobs listing page for
    known large Indian fintech/bank employers and parse the JSON embed.
    """
    jobs = []
    # Known iCIMS portals for major target companies
    portals_list = [
        ("https://careers-visa.icims.com/jobs/search?pr=1&searchKeyword=product+manager", "Visa"),
        ("https://careers-mastercard.icims.com/jobs/search?pr=1&searchKeyword=product+manager", "Mastercard"),
    ]
    for url, company in portals_list:
        html = _safe_get(url)
        if html:
            parsed = _extract_jobs_from_html(html, url, "icims")
            for j in parsed:
                j["company"] = company
                jobs.append(j)
    return jobs


def countries_for_location(location: str) -> list[str] | None:
    ll = (location or "").lower()
    if any(k in ll for k in ("india", "bengaluru", "bangalore", "mumbai", "hyderabad", "pune", "delhi")):
        return ["IN"]
    if any(k in ll for k in ("dubai", "uae", "united arab emirates", "abu dhabi")):
        return ["AE"]
    if any(k in ll for k in ("london", "uk", "united kingdom")):
        return ["GB"]
    if "singapore" in ll:
        return ["SG"]
    if any(k in ll for k in ("united states", "usa", "us -", "new york", "san francisco")):
        return ["US"]
    return None


def matches_location(job_loc: str, target_location: str) -> bool:
    """Checks whether a scraped job location is compatible with the user's selected target location."""
    target = (target_location or "").strip().lower()
    if not target or target in ("all", "any"):
        return True
    jl = (job_loc or "").strip().lower()
    if not jl:
        return True  # Allow missing location string so portals without location aren't silently dropped

    # Explicit region groups
    india_markers = ("india", "bengaluru", "bangalore", "karnataka", "mumbai", "hyderabad", "pune", "chennai", "gurugram", "gurgaon", "noida", "delhi", "ncr")
    uae_markers = ("dubai", "uae", "united arab emirates", "abu dhabi")
    uk_markers = ("london", "uk", "united kingdom", "england", "manchester", "edinburgh")
    sg_markers = ("singapore",)
    us_markers = ("united states", "usa", "new york", "nyc", "san francisco", "seattle", "austin", "boston", "chicago", "california", "texas", "us - remote", "us remote")

    if any(k in target for k in ("bengaluru", "bangalore")):
        # Primary Bengaluru: accept Bengaluru/Bangalore, India-wide/Remote India, reject foreign hubs
        if any(k in jl for k in ("bengaluru", "bangalore", "karnataka")):
            return True
        if any(k in jl for k in (*uae_markers, *uk_markers, *sg_markers, *us_markers, "germany", "canada", "netherlands", "ireland", "europe", "australia")):
            return False
        return "india" in jl or "remote" in jl

    if "india" in target:
        if any(k in jl for k in india_markers):
            return True
        if any(k in jl for k in (*uae_markers, *uk_markers, *sg_markers, *us_markers, "germany", "canada", "netherlands", "ireland")):
            return False
        return "remote" in jl

    if any(k in target for k in ("dubai", "uae", "united arab emirates")):
        return any(k in jl for k in uae_markers)
    if any(k in target for k in ("london", "united kingdom", "uk")):
        return any(k in jl for k in uk_markers)
    if "singapore" in target:
        return any(k in jl for k in sg_markers)
    if any(k in target for k in ("united states", "usa")):
        return any(k in jl for k in us_markers)

    # Generic token fallback
    tokens = [t.strip() for t in re.split(r"[,/]+", target) if len(t.strip()) >= 3]
    return any(t in jl for t in tokens) if tokens else True


def is_within_days(date_str: str | None, max_days: int) -> bool:
    """Returns True if date_str is missing/unparseable or within max_days of now (UTC)."""
    if not max_days or max_days >= 9999 or not date_str:
        return True
    s = str(date_str).strip()
    if not s:
        return True
    low = s.lower()
    if any(k in low for k in ("just now", "today", "hour", "minute", "min", "hr", "1 day ago")):
        return True
    m_days = re.search(r"(\d+)\s+day", low)
    if m_days:
        return int(m_days.group(1)) <= max_days
    if "week" in low or "month" in low:
        return max_days >= 7 if "week" in low else max_days >= 30
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso[:25])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
        return dt >= cutoff
    except Exception:
        # Try YYYY-MM-DD prefix
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
            return dt >= cutoff
        except Exception:
            return True


def search_fresh_24h(
    queries: list[str] | None = None,
    location: str = "Bangalore",
    enabled_portals: list[str] | None = None,
    exclude_companies: list[str] | None = None,
) -> dict:
    """
    Master 24-hour fresh-jobs scraper. Hits Lever, Ashby, Greenhouse,
    SmartRecruiters, Workday, Glassdoor, Workable, JazzHR/Freehire, iCIMS, LinkedIn.
    """
    queries = queries or _DEFAULT_QUERIES
    enabled = set(enabled_portals or [
        "lever", "ashby", "greenhouse", "smartrecruiters",
        "workday", "glassdoor", "workable", "freehire", "icims", "linkedin",
    ])
    all_jobs: list[dict] = []
    portal_counts: dict[str, int] = {}
    errors: list[str] = []
    countries = countries_for_location(location)
    exclude_set = {normalize_company_display(c).lower() for c in (exclude_companies or []) if c}

    scraper_map = {
        "lever": lambda q: _search_lever(q, location),
        "ashby": lambda q: _search_ashby(q, location),
        "greenhouse": lambda q: _search_greenhouse(q, location),
        "smartrecruiters": lambda q: _search_smartrecruiters(q, location),
        "workday": lambda q: _search_workday(q, location),
        "glassdoor": lambda q: _search_glassdoor(q, location),
        "workable": lambda q: _search_workable(q, location),
        "icims": lambda q: _search_icims(q, location),
        "freehire": lambda q: search_freehire(q, jobage_days=1, limit=20, countries=countries).get("results", []),
        "linkedin": lambda q: search_linkedin(q, location=location, jobage_days=1).get("results", []),
    }

    seen_urls: set[str] = set()

    for portal_name, scraper_fn in scraper_map.items():
        if portal_name not in enabled:
            continue
        try:
            for q in queries[:2]:  # max 2 queries per portal to stay polite
                raw = scraper_fn(q)
                added = 0
                for job in raw:
                    url = (job.get("url") or "").strip().rstrip("/")
                    if not url or url in seen_urls:
                        continue
                    comp_norm = normalize_company_display(job.get("company") or "").lower()
                    if comp_norm and any(ex in comp_norm or comp_norm in ex for ex in exclude_set):
                        continue
                    title_low = (job.get("title") or "").lower()
                    if not any(k in title_low for k in ("product", "payments", "acquiring", "fintech", "settlement")):
                        continue
                    if any(av in title_low for av in ("associate product", "associate pm", "apm ", "product manager ii", "pm ii", "pm 2", "intern", "junior", "growth product", "growth pm", "marketing")):
                        continue
                    if not matches_location(job.get("location") or "", location):
                        continue
                    if not is_within_days(job.get("date") or job.get("posted_date"), 1):
                        continue
                    seen_urls.add(url)
                    all_jobs.append(job)
                    added += 1
                portal_counts[portal_name] = portal_counts.get(portal_name, 0) + added
        except Exception as exc:
            errors.append(f"{portal_name}: {exc}")

    return {
        "total": len(all_jobs),
        "results": all_jobs,
        "portal_counts": portal_counts,
        "errors": errors,
    }
