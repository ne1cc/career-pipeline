#!/usr/bin/env python3
"""Public ATS JSON API and niche job-board scraper.

Intent: fetch roles from configurable public ATS JSON APIs (Ashby, Greenhouse,
Lever, SmartRecruiters) via httpx and from niche analytics/startup job boards
with robots.txt checks and polite throttling, deduplicating across sources and
preferring direct ATS URLs.

Contract:
- Reads company slugs and board URLs from `config/ats_companies.yaml` (or `--config`).
- Wraps every source and company slug in error handling so one failure logs a
  warning and never aborts the rest of the run.
- Writes `extra_sources_jobs.csv` in the standard Cockpit `COLUMNS` schema
  unless `--dry-run` is passed.
- CLI flags `--source <name>` and `--dry-run` allow testing individual sources.

Limits:
- Respects `robots.txt` for job boards (404/unreachable treated as allowed) and
  applies a 2-3s per-host delay (default 2.0s) between board requests.
- `ventureloop.com` and `shortlistjobs.com` currently render client-side or expose
  company directories only; their adapters emit a warning and return [] when no
  public job postings are present in plain HTTP responses.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import logging
import os
import re
import sys
import time
import urllib.robotparser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx
import yaml
from bs4 import BeautifulSoup

from cockpit.normalizer import norm_company, norm_title
from jobspy.search_jobs_portals import (
    COLUMNS,
    ROLE_REGEX,
    _strip_html_description,
    is_target_location,
    parse_posted_at,
)

LOGGER = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "ats_companies.yaml"
OUTPUT_FILENAME = "extra_sources_jobs.csv"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}

_ATS_HOSTS = (
    "jobs.ashbyhq.com",
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.smartrecruiters.com",
    "jobs.gem.com",
    "apply.workable.com",
    "jobs.workable.com",
    "myworkdayjobs.com",
)

ATS_SOURCES = ("ashby", "greenhouse", "lever", "smartrecruiters")
BOARD_SOURCES = (
    "analyticsengineeringjobs",
    "realanalystjobs",
    "topstartups",
    "ventureloop",
    "shortlistjobs",
    "dataanalyst",
    "datajobs",
)
ALL_SOURCES = ATS_SOURCES + BOARD_SOURCES


def load_sources_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load YAML config mapping ATS slugs and board settings; returns empty dicts if missing."""
    if not path.is_file():
        LOGGER.warning("Config file not found: %s", path)
        return {"ats": {}, "boards": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        "ats": data.get("ats") or {},
        "boards": data.get("boards") or {},
    }


def is_direct_ats_url(url: str) -> bool:
    """Return True when `url` points directly to a known ATS hosting domain."""
    if not url:
        return False
    host = urlparse(url).netloc.lower()
    return any(host == h or host.endswith(f".{h}") for h in _ATS_HOSTS)


def canonicalize_url(url: str) -> str:
    """Normalize a URL for cross-source deduplication (strip scheme noise, utm params, trailing slash)."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}"


def _build_record(
    source_name: str,
    source_job_id: str,
    title: str,
    company: str,
    job_url: str,
    location: str,
    posted_at: Any,
    description: str = "",
    job_url_direct: str = "",
    is_remote: bool | None = None,
    search_keyword: str = "extra_sources",
) -> dict[str, Any] | None:
    """Build a standardized job dict, returning None when title or URL is missing."""
    clean_title = html.unescape(str(title or "")).strip()
    clean_company = html.unescape(str(company or "Unknown employer")).strip()
    clean_url = str(job_url or "").strip()
    clean_direct = str(job_url_direct or clean_url).strip() or clean_url
    if not clean_title or not clean_url:
        return None

    loc = html.unescape(str(location or "")).strip()
    remote_flag = bool(is_remote) if is_remote is not None else ("remote" in loc.lower())
    parsed_dt = parse_posted_at(posted_at)
    date_posted = parsed_dt.strftime("%Y-%m-%d") if parsed_dt else ""
    posted_iso = parsed_dt.isoformat() if parsed_dt else ""
    now_iso = datetime.now(timezone.utc).isoformat()
    raw_id = str(source_job_id or clean_url).strip()

    return {
        "id": f"{source_name}-{raw_id}",
        "site": source_name,
        "job_url": clean_url,
        "job_url_direct": clean_direct,
        "title": clean_title,
        "company": clean_company,
        "location": loc,
        "date_posted": date_posted,
        "posted_at": posted_iso,
        "first_seen_at": now_iso,
        "description": _strip_html_description(description),
        "is_remote": remote_flag,
        "search_keyword": search_keyword,
        "_source_name": source_name,
        "_source_job_id": raw_id,
    }


def deduplicate_jobs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate records by `(source_name, company, source_job_id)` then canonical URL / `(company, title)`.

    Contract:
    - Exact intra-source duplicates collapse on `(source_name, norm_company, source_job_id)`.
    - Cross-source collisions collapse on canonical ATS URL or `(norm_company, norm_title)`.
    - When duplicates collide across sources, the entry with a direct ATS URL wins.
    """
    # 1. Exact primary-key dedup within each source
    by_pk: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in records:
        src = str(rec.get("_source_name") or rec.get("site") or "")
        comp = norm_company(str(rec.get("company") or ""))
        sid = str(rec.get("_source_job_id") or rec.get("id") or rec.get("job_url") or "")
        pk = (src, comp, sid)
        by_pk.setdefault(pk, rec)

    # 2. Cross-source dedup preferring direct ATS URLs
    def _rank(rec: dict[str, Any]) -> tuple[int, int]:
        direct = is_direct_ats_url(str(rec.get("job_url_direct") or rec.get("job_url") or ""))
        has_desc = 1 if rec.get("description") else 0
        return (1 if direct else 0, has_desc)

    by_url: dict[str, dict[str, Any]] = {}
    by_ct: dict[tuple[str, str], dict[str, Any]] = {}
    winners: list[dict[str, Any]] = []

    for rec in by_pk.values():
        canon = canonicalize_url(str(rec.get("job_url_direct") or rec.get("job_url") or ""))
        ct_key = (norm_company(str(rec.get("company") or "")), norm_title(str(rec.get("title") or "")))

        existing = by_url.get(canon) if canon else None
        if existing is None and ct_key[0] and ct_key[1]:
            existing = by_ct.get(ct_key)

        if existing is None:
            if canon:
                by_url[canon] = rec
            if ct_key[0] and ct_key[1]:
                by_ct[ct_key] = rec
            winners.append(rec)
        elif _rank(rec) > _rank(existing):
            idx = winners.index(existing)
            winners[idx] = rec
            if canon:
                by_url[canon] = rec
            if ct_key[0] and ct_key[1]:
                by_ct[ct_key] = rec

    return winners


class PoliteFetcher:
    """Thin httpx wrapper enforcing robots.txt checks and a per-host throttle for job boards.

    Contract:
    - `get_json(url)` fetches JSON directly without robots.txt checks (for official public APIs).
    - `get_html(url)` checks robots.txt (cached per host), sleeps `min_delay` per host,
      and returns response text or None when disallowed or errored.
    """

    def __init__(self, client: httpx.Client, min_delay: float = 2.0) -> None:
        self.client = client
        self.min_delay = max(0.0, float(min_delay))
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_hit: dict[str, float] = {}

    def _throttle(self, host: str) -> None:
        if self.min_delay <= 0:
            return
        last = self._last_hit.get(host)
        if last is not None:
            wait = self.min_delay - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    def is_allowed(self, url: str) -> bool:
        """Check robots.txt for `url`; 404 or unreachable robots.txt defaults to allowed."""
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host not in self._robots_cache:
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
            rp: urllib.robotparser.RobotFileParser | None = None
            try:
                resp = self.client.get(robots_url, timeout=10.0)
                if resp.status_code == 200:
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(resp.text.splitlines())
            except httpx.HTTPError as exc:
                LOGGER.debug("robots.txt fetch failed for %s: %s", host, exc)
            self._robots_cache[host] = rp
        parser = self._robots_cache[host]
        return True if parser is None else parser.can_fetch("*", url)

    def get_json(self, url: str) -> Any:
        """GET a public JSON API endpoint and raise on HTTP or decode errors."""
        resp = self.client.get(url)
        resp.raise_for_status()
        return resp.json()

    def get_html(self, url: str) -> str | None:
        """GET a public HTML page honoring robots.txt and per-host throttling."""
        if not self.is_allowed(url):
            LOGGER.warning("Blocked by robots.txt, skipping: %s", url)
            return None
        host = urlparse(url).netloc.lower()
        self._throttle(host)
        resp = self.client.get(url)
        resp.raise_for_status()
        return resp.text


# ---------------------------------------------------------------------------
# Official Public ATS JSON API Adapters
# ---------------------------------------------------------------------------


def parse_ashby_payload(slug: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize an Ashby posting-api JSON response into standard job dicts."""
    out: list[dict[str, Any]] = []
    for j in data.get("jobs") or []:
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        secondary = [s.get("location", "") for s in (j.get("secondaryLocations") or []) if isinstance(s, dict)]
        full_loc = ", ".join(p for p in [loc, *secondary] if p)
        url = j.get("jobUrl") or j.get("applyUrl") or ""
        apply_url = j.get("applyUrl") or url
        rec = _build_record(
            source_name="ashby",
            source_job_id=str(j.get("id") or url),
            title=j.get("title") or "",
            company=slug,
            job_url=url,
            job_url_direct=apply_url,
            location=full_loc,
            posted_at=j.get("publishedAt"),
            description=j.get("descriptionPlain") or j.get("descriptionHtml") or "",
            is_remote=j.get("isRemote"),
            search_keyword="ats_ashby",
        )
        if rec:
            out.append(rec)
    return out


def parse_greenhouse_payload(slug: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a Greenhouse boards-api JSON response into standard job dicts."""
    out: list[dict[str, Any]] = []
    for j in data.get("jobs") or []:
        loc = (j.get("location") or {}).get("name", "") if isinstance(j.get("location"), dict) else str(j.get("location") or "")
        url = j.get("absolute_url") or ""
        rec = _build_record(
            source_name="greenhouse",
            source_job_id=str(j.get("id") or url),
            title=j.get("title") or "",
            company=slug,
            job_url=url,
            job_url_direct=url,
            location=loc,
            posted_at=j.get("updated_at"),
            description=j.get("content") or "",
            search_keyword="ats_greenhouse",
        )
        if rec:
            out.append(rec)
    return out


def parse_lever_payload(slug: str, data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize a Lever postings JSON list into standard job dicts."""
    out: list[dict[str, Any]] = []
    for j in data if isinstance(data, list) else []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ""
        workplace = str(j.get("workplaceType") or "").lower()
        is_remote = workplace == "remote" or "remote" in loc.lower()
        created = j.get("createdAt")
        # Lever returns createdAt in epoch milliseconds.
        posted_val = created / 1000.0 if isinstance(created, (int, float)) and created > 1e11 else created
        url = j.get("hostedUrl") or j.get("applyUrl") or ""
        apply_url = j.get("applyUrl") or url
        rec = _build_record(
            source_name="lever",
            source_job_id=str(j.get("id") or url),
            title=j.get("text") or "",
            company=slug,
            job_url=url,
            job_url_direct=apply_url,
            location=loc,
            posted_at=posted_val,
            description=j.get("descriptionPlain") or j.get("description") or "",
            is_remote=is_remote,
            search_keyword="ats_lever",
        )
        if rec:
            out.append(rec)
    return out


def parse_smartrecruiters_payload(slug: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a SmartRecruiters postings JSON response into standard job dicts."""
    out: list[dict[str, Any]] = []
    for j in data.get("content") or []:
        job_id = str(j.get("id") or j.get("uuid") or "")
        company_name = (j.get("company") or {}).get("name") or slug
        loc_obj = j.get("location") or {}
        loc = loc_obj.get("fullLocation") or ", ".join(
            p for p in [loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")] if p
        )
        is_remote = bool(loc_obj.get("remote")) or "remote" in str(loc).lower()
        url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}" if job_id else str(j.get("ref") or "")
        rec = _build_record(
            source_name="smartrecruiters",
            source_job_id=job_id or url,
            title=j.get("name") or "",
            company=company_name,
            job_url=url,
            job_url_direct=url,
            location=loc,
            posted_at=j.get("releasedDate"),
            description=j.get("jobAd", {}).get("sections", {}).get("jobDescription", {}).get("text", "")
            if isinstance(j.get("jobAd"), dict)
            else "",
            is_remote=is_remote,
            search_keyword="ats_smartrecruiters",
        )
        if rec:
            out.append(rec)
    return out


def _scrape_ats_group(
    ats_name: str,
    slugs: list[str],
    url_template: str,
    parser: Callable[[str, Any], list[dict[str, Any]]],
    fetcher: PoliteFetcher,
    smoke_test: bool = False,
) -> list[dict[str, Any]]:
    """Fetch every configured slug for one ATS API, skipping individual failures."""
    targets = slugs[:1] if smoke_test else slugs
    results: list[dict[str, Any]] = []
    for slug in targets:
        url = url_template.format(company_slug=slug)
        try:
            payload = fetcher.get_json(url)
            parsed = parser(slug, payload)
            LOGGER.info("%s[%s]: %d postings", ats_name, slug, len(parsed))
            results.extend(parsed)
        except Exception as exc:
            LOGGER.warning("%s[%s] failed (%s): %s", ats_name, slug, url, exc)
    return results


# ---------------------------------------------------------------------------
# Niche Job Board Adapters (JSON-LD / HTML)
# ---------------------------------------------------------------------------


def _extract_ld_json_nodes(html_text: str) -> list[dict[str, Any]]:
    """Return all dict nodes from `<script type='application/ld+json'>` blocks (flattening `@graph`)."""
    soup = BeautifulSoup(html_text, "html.parser")
    nodes: list[dict[str, Any]] = []
    for tag in soup.find_all("script", type="application/ld+json"):
        if not tag.string:
            continue
        try:
            data = json.loads(tag.string)
        except (ValueError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if "@graph" in item and isinstance(item["@graph"], list):
                nodes.extend(n for n in item["@graph"] if isinstance(n, dict))
            else:
                nodes.append(item)
    return nodes


def parse_itemlist_urls(html_text: str, base_url: str) -> list[str]:
    """Extract listing URLs from a schema.org `ItemList` JSON-LD block."""
    urls: list[str] = []
    for node in _extract_ld_json_nodes(html_text):
        if node.get("@type") != "ItemList":
            continue
        for elem in node.get("itemListElement") or []:
            if isinstance(elem, dict) and elem.get("url"):
                urls.append(urljoin(base_url, str(elem["url"])))
    return urls


def parse_jobposting_ld(source_name: str, html_text: str, page_url: str) -> dict[str, Any] | None:
    """Parse a `JobPosting` JSON-LD node from a detail page into a standard job dict."""
    for node in _extract_ld_json_nodes(html_text):
        if node.get("@type") != "JobPosting":
            continue
        org = node.get("hiringOrganization") or {}
        company = org.get("name") if isinstance(org, dict) else str(org or "")
        loc_parts: list[str] = []
        raw_loc = node.get("jobLocation") or []
        for loc in raw_loc if isinstance(raw_loc, list) else [raw_loc]:
            if isinstance(loc, dict):
                addr = loc.get("address") or {}
                if isinstance(addr, dict):
                    part = ", ".join(
                        str(addr[k])
                        for k in ("addressLocality", "addressRegion", "addressCountry")
                        if addr.get(k)
                    )
                    if part:
                        loc_parts.append(part)
        if str(node.get("jobLocationType") or "").upper() == "TELECOMMUTE":
            loc_parts.append("Remote, US")
        location = "; ".join(loc_parts)
        url = str(node.get("url") or page_url)
        ident = node.get("identifier")
        source_job_id = str(ident.get("value") if isinstance(ident, dict) else ident or url)
        return _build_record(
            source_name=source_name,
            source_job_id=source_job_id,
            title=str(node.get("title") or ""),
            company=str(company or "Unknown employer"),
            job_url=url,
            job_url_direct=url,
            location=location,
            posted_at=node.get("datePosted"),
            description=str(node.get("description") or ""),
            search_keyword=f"board_{source_name}",
        )
    return None


def _scrape_ld_board(
    source_name: str,
    list_urls: list[str],
    fetcher: PoliteFetcher,
    max_details: int = 20,
) -> list[dict[str, Any]]:
    """Collect jobs from board pages exposing `ItemList` JSON-LD -> detail `JobPosting` JSON-LD."""
    detail_urls: list[str] = []
    for list_url in list_urls:
        page = fetcher.get_html(list_url)
        if not page:
            continue
        for u in parse_itemlist_urls(page, list_url):
            if u not in detail_urls:
                detail_urls.append(u)

    results: list[dict[str, Any]] = []
    for detail_url in detail_urls[:max_details]:
        try:
            detail_html = fetcher.get_html(detail_url)
            if not detail_html:
                continue
            rec = parse_jobposting_ld(source_name, detail_html, detail_url)
            if rec:
                results.append(rec)
        except Exception as exc:
            LOGGER.warning("%s detail failed (%s): %s", source_name, detail_url, exc)
    return results


def parse_topstartups_html(html_text: str) -> list[dict[str, Any]]:
    """Parse TopStartups `/jobs/` HTML cards (linking directly to employer ATS boards)."""
    soup = BeautifulSoup(html_text, "html.parser")
    results: list[dict[str, Any]] = []
    for h5 in soup.find_all("h5", id="job-title"):
        title_link = h5.find_parent("a", href=True)
        if not title_link:
            continue
        job_url = str(title_link["href"]).strip()
        title = h5.get_text(" ", strip=True)
        container = title_link.parent
        company = "Unknown startup"
        if container:
            h7 = container.find("h7")
            if h7:
                company = h7.get_text(" ", strip=True)
            card_text = container.get_text(" | ", strip=True)
        else:
            card_text = ""
        location = "Remote, US" if "remote" in card_text.lower() else ""
        rec = _build_record(
            source_name="topstartups",
            source_job_id=job_url,
            title=title,
            company=company,
            job_url=job_url,
            job_url_direct=job_url,
            location=location,
            posted_at=None,
            description=card_text[:400],
            search_keyword="board_topstartups",
        )
        if rec:
            results.append(rec)
    return results


def parse_dataanalyst_list_urls(html_text: str, base_url: str = "https://www.dataanalyst.com/") -> list[str]:
    """Extract `/job/<slug>` detail page URLs from dataanalyst.com."""
    soup = BeautifulSoup(html_text, "html.parser")
    urls: list[str] = []
    for a in soup.find_all("a", href=re.compile(r"^/job/[^/]+")):
        full = urljoin(base_url, a["href"])
        if full not in urls:
            urls.append(full)
    return urls


def parse_datajobs_html(html_text: str, base_url: str = "https://datajobs.com/") -> list[dict[str, Any]]:
    """Parse DataJobs HTML listing links shaped like `/<company>/<role>-Job~<id>`."""
    soup = BeautifulSoup(html_text, "html.parser")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=re.compile(r"~(\d+)")):
        href = str(a["href"])
        full_url = urljoin(base_url, href)
        if full_url in seen:
            continue
        seen.add(full_url)
        raw_text = a.get_text(" ", strip=True)
        m_id = re.search(r"~(\d+)", href)
        job_id = m_id.group(1) if m_id else full_url
        if "–" in raw_text:
            title, _, company = raw_text.partition("–")
        elif " - " in raw_text:
            title, _, company = raw_text.partition(" - ")
        else:
            title, company = raw_text, "DataJobs Employer"
        rec = _build_record(
            source_name="datajobs",
            source_job_id=job_id,
            title=title.strip(),
            company=company.strip() or "DataJobs Employer",
            job_url=full_url,
            job_url_direct=full_url,
            location="",
            posted_at=None,
            search_keyword="board_datajobs",
        )
        if rec:
            results.append(rec)
    return results


def _scrape_board(
    name: str,
    cfg: dict[str, Any],
    fetcher: PoliteFetcher,
    smoke_test: bool = False,
) -> list[dict[str, Any]]:
    """Dispatch one job board adapter with graceful warnings for client-side/directory sites."""
    if not cfg.get("enabled", True):
        return []
    max_details = 5 if smoke_test else 20

    if name == "analyticsengineeringjobs":
        return _scrape_ld_board(name, [cfg.get("url", "https://analyticsengineeringjobs.com/")], fetcher, max_details=max_details)

    if name == "realanalystjobs":
        urls = cfg.get("urls") or ["https://realanalystjobs.com/jobs/data-analyst-jobs-in-usa"]
        if smoke_test:
            urls = urls[:1]
        return _scrape_ld_board(name, list(urls), fetcher, max_details=max_details)

    if name == "topstartups":
        page = fetcher.get_html(cfg.get("url", "https://topstartups.io/jobs/?industries=Analytics"))
        return parse_topstartups_html(page) if page else []

    if name == "dataanalyst":
        url = cfg.get("url", "https://www.dataanalyst.com/")
        page = fetcher.get_html(url)
        if not page:
            return []
        results: list[dict[str, Any]] = []
        for detail_url in parse_dataanalyst_list_urls(page, url)[:max_details]:
            try:
                detail_html = fetcher.get_html(detail_url)
                if not detail_html:
                    continue
                rec = parse_jobposting_ld(name, detail_html, detail_url)
                if rec:
                    results.append(rec)
            except Exception as exc:
                LOGGER.warning("dataanalyst detail failed (%s): %s", detail_url, exc)
        return results

    if name == "datajobs":
        url = cfg.get("url", "https://datajobs.com/Entry-Level-Data-Analytics-Jobs")
        page = fetcher.get_html(url)
        return parse_datajobs_html(page, url) if page else []

    if name in ("ventureloop", "shortlistjobs"):
        url = cfg.get("url", "")
        page = fetcher.get_html(url)
        if not page:
            return []
        # Try schema.org JobPosting first if the site adds server-rendered markup later.
        ld_rec = parse_jobposting_ld(name, page, url)
        if ld_rec:
            return [ld_rec]
        LOGGER.warning(
            "%s returned HTTP 200 but exposes no server-rendered job postings; skipping.",
            name,
        )
        return []

    LOGGER.warning("Unknown board source: %s", name)
    return []


# ---------------------------------------------------------------------------
# Orchestration & CLI
# ---------------------------------------------------------------------------


def collect_sources(
    config: dict[str, Any],
    selected_sources: list[str] | None = None,
    hours_old: int = 336,
    smoke_test: bool = False,
    min_delay: float = 2.0,
    client: httpx.Client | None = None,
    apply_filters: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Run all selected ATS and board adapters, filter, and deduplicate.

    Contract:
    - Returns `(deduplicated_records, failure_count)`.
    - Each source is isolated so HTTP blocks, timeouts, or parse errors log a
      warning and increment `failure_count` without crashing the run.
    """
    selected = {s.strip().lower() for s in selected_sources} if selected_sources else set(ALL_SOURCES)
    ats_cfg = config.get("ats") or {}
    boards_cfg = config.get("boards") or {}

    owns_client = client is None
    http_client = client or httpx.Client(headers=HEADERS, timeout=15.0, follow_redirects=True)
    fetcher = PoliteFetcher(http_client, min_delay=min_delay)

    raw_records: list[dict[str, Any]] = []
    failures = 0

    ats_specs = (
        ("ashby", "https://api.ashbyhq.com/posting-api/job-board/{company_slug}", parse_ashby_payload),
        ("greenhouse", "https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs?content=true", parse_greenhouse_payload),
        ("lever", "https://api.lever.co/v0/postings/{company_slug}?mode=json", parse_lever_payload),
        ("smartrecruiters", "https://api.smartrecruiters.com/v1/companies/{company_slug}/postings", parse_smartrecruiters_payload),
    )

    try:
        # 1. Official public ATS JSON APIs
        for ats_name, template, parser in ats_specs:
            if ats_name not in selected:
                continue
            slugs = [str(s).strip() for s in (ats_cfg.get(ats_name) or []) if str(s).strip()]
            if not slugs:
                LOGGER.info("%s: no company slugs configured, skipping.", ats_name)
                continue
            try:
                raw_records.extend(
                    _scrape_ats_group(ats_name, slugs, template, parser, fetcher, smoke_test=smoke_test)
                )
            except Exception as exc:
                failures += 1
                LOGGER.warning("ATS source %s failed: %s", ats_name, exc)

        # 2. Niche job boards (robots.txt + throttle)
        for board_name in BOARD_SOURCES:
            if board_name not in selected:
                continue
            try:
                board_jobs = _scrape_board(board_name, boards_cfg.get(board_name) or {}, fetcher, smoke_test=smoke_test)
                LOGGER.info("%s: %d raw postings", board_name, len(board_jobs))
                raw_records.extend(board_jobs)
            except Exception as exc:
                failures += 1
                LOGGER.warning("Board source %s failed: %s", board_name, exc)
    finally:
        if owns_client:
            http_client.close()

    # 3. Filter for target role family, location (when present), and recency (when date exists)
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=max(1, hours_old))
    filtered: list[dict[str, Any]] = []
    for rec in raw_records:
        if apply_filters:
            if not ROLE_REGEX.search(str(rec.get("title") or "")):
                continue
            loc = str(rec.get("location") or "")
            if loc and not is_target_location(loc, bool(rec.get("is_remote"))):
                continue
            posted_dt = parse_posted_at(rec.get("posted_at") or rec.get("date_posted"))
            if posted_dt is not None and (posted_dt < cutoff or posted_dt > now_utc + timedelta(days=1)):
                continue
        filtered.append(rec)

    deduped = deduplicate_jobs(filtered)
    deduped.sort(key=lambda r: r.get("posted_at") or r.get("date_posted") or "", reverse=True)
    return deduped, failures


def write_csv(records: list[dict[str, Any]], out_path: Path) -> Path:
    """Atomically write job records to `out_path` using the standard Cockpit CSV columns."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, quoting=csv.QUOTE_NONNUMERIC, escapechar="\\")
        writer.writeheader()
        writer.writerows({k: rec.get(k, "") for k in COLUMNS} for rec in records)
    os.replace(tmp, out_path)
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape public ATS JSON APIs and niche job boards.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to ats_companies.yaml")
    parser.add_argument(
        "--source",
        action="append",
        help="Run only specified source(s) (repeatable or comma-separated).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print summary without writing CSV.")
    parser.add_argument("--smoke-test", action="store_true", help="Limit each source to 1 slug / 5 detail pages.")
    parser.add_argument("--hours-old", type=int, default=336, help="Keep postings from the last N hours (default: 336).")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between job-board requests (default: 2.0).")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    selected: list[str] | None = None
    if args.source:
        selected = [part.strip() for item in args.source for part in item.split(",") if part.strip()]

    config = load_sources_config(args.config)
    jobs, failures = collect_sources(
        config=config,
        selected_sources=selected,
        hours_old=args.hours_old,
        smoke_test=args.smoke_test,
        min_delay=args.delay,
    )

    if args.dry_run:
        print(f"[DRY RUN] Collected {len(jobs)} unique matching jobs ({failures} source failures).")
        for rec in jobs[:10]:
            print(f"  - [{rec['site']}] {rec['company']} | {rec['title']} | {rec['job_url_direct']}")
        return

    now = datetime.now()
    default_dir = Path(__file__).parent / "scraped jobs" / "results" / now.strftime("%Y_%m") / now.strftime("%Y_%m_%d")
    results_dir = Path(os.environ.get("JOBSPY_RESULTS_DIR", default_dir))
    out_csv = write_csv(jobs, results_dir / OUTPUT_FILENAME)
    print(f"DONE: {len(jobs)} jobs written to {out_csv} ({failures} source failures)")


if __name__ == "__main__":
    main()
