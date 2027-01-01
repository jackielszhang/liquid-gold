"""Download helpers with retries, discovery, and content-type awareness.

SA fuel sources rotate file URLs daily/monthly. We discover the latest PDF
from a stable listing page, then download with a browser-like User-Agent.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen
from urllib.parse import unquote

from scripts.fuel_calendar import today_sast


USER_AGENT = "Mozilla/5.0 (compatible; LiquidGold/1.0; +https://github.com/jackielszhang/liquid-gold)"
DEFAULT_TIMEOUT = 30
MAX_RETRIES = 3

# Stable listing page — not the daily file URLs themselves.
CEF_DAILY_INDEX_URL = "https://cefgroup.co.za/daily-basic-fuel-price/"
CEF_MONTHLY_INDEX_URL = "https://cefgroup.co.za/monthly-press-release/"

DAILY_PDF_RE = re.compile(
    r"(https?://[^\s\"'<>]+/Daily-(\d{2})-(\d{2})-(\d{4})\.pdf)",
    re.IGNORECASE,
)
DAILY_PDF_REL_RE = re.compile(
    r"(/wp-content/uploads/[^\s\"'<>]*Daily-(\d{2})-(\d{2})-(\d{4})\.pdf)",
    re.IGNORECASE,
)
YEAR_PAGE_RE = re.compile(r"https?://cefgroup\.co\.za/(\d{4})-(\d+)/?", re.IGNORECASE)


@dataclass
class DownloadResult:
    url: str
    path: Path
    content_type: str | None


def _request(url: str, timeout: int = DEFAULT_TIMEOUT):
    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
        },
    )
    return urlopen(request, timeout=timeout)


def fetch_bytes(url: str, timeout: int = DEFAULT_TIMEOUT) -> tuple[bytes, str | None, str]:
    """GET url with retries. Returns (body, content_type, final_url)."""

    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            with _request(url, timeout=timeout) as response:
                body = response.read()
                content_type = response.headers.get_content_type()
                final_url = response.geturl()
                return body, content_type, final_url
        except (OSError, URLError, TimeoutError, HTTPError) as exc:
            last_error = exc
            # Brief backoff: 1s, 2s, 4s before giving up.
            if attempt < MAX_RETRIES - 1:
                time.sleep(2**attempt)
    raise URLError(f"failed to fetch {url}: {last_error}")


def fetch_text(url: str, timeout: int = DEFAULT_TIMEOUT) -> tuple[str, str]:
    body, _, final_url = fetch_bytes(url, timeout=timeout)
    return body.decode("utf-8", errors="replace"), final_url


def _extension_for(content_type: str | None, url: str, body: bytes) -> str:
    """Prefer magic bytes / Content-Type over the URL path suffix."""

    if body.startswith(b"%PDF"):
        return ".pdf"
    if body.startswith(b"PK\x03\x04"):
        return ".zip"
    lowered = (content_type or "").lower()
    if "pdf" in lowered:
        return ".pdf"
    if "zip" in lowered:
        return ".zip"
    if "html" in lowered:
        return ".html"
    if "csv" in lowered or "text/plain" in lowered:
        path_name = Path(urlparse(url).path).name
        if "." in path_name:
            return Path(path_name).suffix.lower()
        return ".txt" if "text/plain" in lowered else ".csv"
    path_name = Path(urlparse(url).path).name
    suffix = Path(path_name).suffix.lower()
    return suffix if suffix else ".bin"


def download(url: str, destination_dir: Path) -> DownloadResult:
    destination_dir.mkdir(parents=True, exist_ok=True)
    body, content_type, final_url = fetch_bytes(url)
    parsed = urlparse(final_url)
    stem = Path(parsed.path).stem or "downloaded-source"
    extension = _extension_for(content_type, final_url, body)
    destination = destination_dir / f"{stem}{extension}"
    destination.write_bytes(body)
    return DownloadResult(url=final_url, path=destination, content_type=content_type)


def safe_download(url: str | None, destination_dir: Path) -> DownloadResult | None:
    if not url:
        return None
    try:
        return download(url, destination_dir)
    except (OSError, URLError, TimeoutError, HTTPError, ValueError):
        return None


def _recent_year_pages(index_html: str, today: date) -> list[str]:
    """Use linked current and prior calendar-year archives, never guess a slug."""
    pages: dict[int, tuple[int, str]] = {}
    for match in YEAR_PAGE_RE.finditer(index_html):
        year, slug = int(match.group(1)), int(match.group(2))
        if today.year - 1 <= year <= today.year:
            pages[year] = max(pages.get(year, (0, "")), (slug, match.group(0)))
    return [pages[year][1] for year in sorted(pages, reverse=True)]


def discover_latest_cef_daily_pdf(index_url: str = CEF_DAILY_INDEX_URL) -> str:
    """Resolve the latest dated CEF daily PDF, including the New Year gap.

    A newly linked archive may be missing or empty before the first trading-day
    report. The previous archive remains authoritative for its own publication
    dates; downstream effective-date and forecast freshness checks still apply.
    """
    today = today_sast()
    index_html, index_final = fetch_text(index_url)
    pages = _recent_year_pages(index_html, today)
    failures: list[str] = []
    latest: tuple[date, str] | None = None
    for page in pages:
        try:
            html, final_url = fetch_text(page)
        except (OSError, URLError) as exc:
            failures.append(f"{page}: {exc}")
            continue
        found: list[tuple[date, str]] = []
        for pattern in (DAILY_PDF_RE, DAILY_PDF_REL_RE):
            for match in pattern.finditer(html):
                try:
                    published = date(int(match.group(4)), int(match.group(3)), int(match.group(2)))
                except ValueError:
                    continue
                url = urljoin(final_url, match.group(1))
                if (today.year - 1 <= published.year <= today.year and published <= today
                        and urlparse(url).hostname in {"cefgroup.co.za", "www.cefgroup.co.za"}):
                    found.append((published, url))
        if found:
            latest = max([*found, latest] if latest else found)
            if latest[0].year == today.year:
                return latest[1]
        else:
            failures.append(f"{page}: no valid Daily-*.pdf links")
    if latest:
        return latest[1]
    raise ValueError(f"no verified CEF daily PDF found from {index_final}: " + "; ".join(failures))


def discover_latest_cef_release(today: date | None = None) -> str:
    """Find the newest monthly announcement already in effect, including January rollover."""
    today = today or today_sast()
    index, index_url = fetch_text(CEF_MONTHLY_INDEX_URL)
    pages = _recent_year_pages(index, today)
    candidates: list[tuple[date, str]] = []
    for page in pages:
        try:
            html, final_url = fetch_text(page)
        except (OSError, URLError):
            continue
        for href in re.findall(r'href=["\']([^"\']+)["\']', html, re.IGNORECASE):
            match = re.search(r"Change[- ](\d{1,2})[- ]([A-Za-z]+)[- ](20\d{2})", unquote(href), re.IGNORECASE)
            if not match or urlparse(urljoin(final_url, href)).hostname not in {"cefgroup.co.za", "www.cefgroup.co.za"}:
                continue
            effective = datetime.strptime(" ".join(match.groups()), "%d %B %Y").date()
            if effective <= today and href.lower().endswith(".pdf"):
                candidates.append((effective, urljoin(final_url, href)))
        if candidates:
            break
    if not candidates:
        raise ValueError(f"no effective CEF monthly announcement found at {index_url}")
    return max(candidates)[1]

