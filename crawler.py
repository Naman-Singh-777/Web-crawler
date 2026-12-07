"""Read a sitemap, fetch every page it lists, and write the results to a CSV file.

Usage:
    python crawler.py https://example.com/sitemap.xml --out results.csv
    python crawler.py https://example.com/sitemap.xml --pattern "v\\d+\\.\\d+" --workers 4

Pages disallowed by robots.txt are skipped. Requests to one host are spaced out by
--delay seconds even when several workers are running.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

USER_AGENT = "sitemap-crawler/1.0 (+https://github.com/Naman-Singh-777/Web-crawler)"
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_SITEMAP_DEPTH = 3


class SitemapError(Exception):
    """The top-level sitemap could not be fetched."""


@dataclass
class PageResult:
    url: str
    status: int | None = None
    title: str = ""
    matches: list[str] = field(default_factory=list)
    error: str = ""


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def get_with_retries(session, url, *, timeout=10, retries=3, backoff=1.0, sleep=time.sleep):
    """GET a URL, retrying connection errors and 429/5xx responses with exponential backoff.

    Returns (response, None) on success, or (None, error message) once the retries run out.
    Other statuses, such as 404, are returned as normal responses and not retried.
    """
    error = ""
    for attempt in range(retries + 1):
        try:
            response = session.get(url, timeout=timeout)
        except requests.RequestException as exc:
            error = f"{type(exc).__name__}: {exc}"
        else:
            if response.status_code not in RETRY_STATUSES:
                return response, None
            error = f"HTTP {response.status_code}"
        if attempt < retries:
            sleep(backoff * 2**attempt)
    return None, f"{error} after {retries + 1} attempts"


def parse_sitemap(xml_text: str) -> tuple[list[str], list[str]]:
    """Return (page URLs, child sitemap URLs) for a urlset or a sitemap index."""
    # html.parser on purpose: unlike an XML parser it never expands entities, so a hostile
    # sitemap cannot trigger an entity-expansion attack. Silence bs4's "this is XML" hint.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(xml_text, "html.parser")
    locs = [loc.get_text(strip=True) for loc in soup.find_all("loc")]
    locs = [loc for loc in locs if loc.startswith(("http://", "https://"))]
    if soup.find("sitemapindex"):
        return [], locs
    return locs, []


def load_sitemap(session, sitemap_url, *, timeout=10, retries=3, backoff=1.0, sleep=time.sleep):
    """Collect page URLs from a sitemap, following sitemap indexes a few levels deep.

    A failure on the top-level sitemap raises SitemapError. A child sitemap that fails
    is reported on stderr and skipped. Duplicates are removed and order is kept.
    """
    seen: set[str] = set()
    urls: list[str] = []

    def walk(url: str, depth: int) -> None:
        if url in seen or depth > MAX_SITEMAP_DEPTH:
            return
        seen.add(url)
        response, error = get_with_retries(
            session, url, timeout=timeout, retries=retries, backoff=backoff, sleep=sleep
        )
        if response is None or response.status_code >= 400:
            message = f"could not fetch sitemap {url}: {error or 'HTTP ' + str(response.status_code)}"
            if depth == 0:
                raise SitemapError(message)
            print(f"warning: {message}", file=sys.stderr)
            return
        pages, children = parse_sitemap(response.text)
        urls.extend(pages)
        for child in children:
            walk(child, depth + 1)

    walk(sitemap_url, 0)
    return list(dict.fromkeys(urls))


class Throttle:
    """Space out request starts so each host sees at most one per `delay` seconds."""

    def __init__(self, delay: float, clock=time.monotonic, sleep=time.sleep):
        self.delay = delay
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_start: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = urlsplit(url).netloc
        with self._lock:
            now = self._clock()
            start = max(now, self._next_start.get(host, now))
            self._next_start[host] = start + self.delay
        if start > now:
            self._sleep(start - now)


class Robots:
    """Per-site robots.txt rules, fetched once per origin.

    401/403 blocks the whole site, other 4xx (such as 404) allows everything, and a 5xx
    or a network error blocks everything, so a flaky robots.txt never leads to crawling
    pages the owner may have disallowed.
    """

    def __init__(self, session, timeout: float = 10):
        self._session = session
        self._timeout = timeout
        self._parsers: dict[str, RobotFileParser] = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            parser = self._parsers.get(origin)
            if parser is None:
                parser = self._parsers[origin] = self._load(origin)
        return parser.can_fetch(USER_AGENT, url)

    def _load(self, origin: str) -> RobotFileParser:
        parser = RobotFileParser()
        try:
            response = self._session.get(f"{origin}/robots.txt", timeout=self._timeout)
        except requests.RequestException:
            parser.disallow_all = True
            return parser
        status = response.status_code
        if status in (401, 403) or status >= 500:
            parser.disallow_all = True
        elif status >= 400:
            parser.allow_all = True
        else:
            parser.parse(response.text.splitlines())
        return parser


def extract(html: str, pattern: re.Pattern | None) -> tuple[str, list[str]]:
    """Return the page title and the sorted, de-duplicated matches of `pattern`."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    matches = sorted({m.group(0) for m in pattern.finditer(html)}) if pattern else []
    return title, matches


class Crawler:
    def __init__(
        self,
        *,
        session_factory=make_session,
        workers: int = 4,
        delay: float = 1.0,
        timeout: float = 10,
        retries: int = 3,
        backoff: float = 1.0,
        pattern: re.Pattern | None = None,
        respect_robots: bool = True,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        self.session_factory = session_factory
        self.workers = workers
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.pattern = pattern
        self.sleep = sleep
        self.throttle = Throttle(delay, clock=clock, sleep=sleep)
        self.robots = Robots(session_factory(), timeout=timeout) if respect_robots else None
        self._local = threading.local()

    def _session(self):
        # requests.Session is not guaranteed thread-safe, so each worker thread keeps its own.
        if not hasattr(self._local, "session"):
            self._local.session = self.session_factory()
        return self._local.session

    def crawl_page(self, url: str) -> PageResult:
        if self.robots is not None and not self.robots.allowed(url):
            return PageResult(url, error="blocked by robots.txt")
        self.throttle.wait(url)
        response, error = get_with_retries(
            self._session(), url,
            timeout=self.timeout, retries=self.retries, backoff=self.backoff, sleep=self.sleep,
        )
        if response is None:
            return PageResult(url, error=error)
        result = PageResult(url, status=response.status_code)
        content_type = response.headers.get("Content-Type", "text/html")
        if response.status_code < 400 and "html" in content_type.lower():
            result.title, result.matches = extract(response.text, self.pattern)
        return result

    def crawl(self, urls: list[str], on_progress=None) -> list[PageResult]:
        """Crawl all URLs with a worker pool. Results come back in the order of `urls`."""
        results: list[PageResult | None] = [None] * len(urls)
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {pool.submit(self.crawl_page, url): i for i, url in enumerate(urls)}
            for done, future in enumerate(as_completed(futures), start=1):
                results[futures[future]] = future.result()
                if on_progress:
                    on_progress(done, len(urls))
        return results  # type: ignore[return-value]


def write_csv(results: list[PageResult], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["url", "status", "title", "matches", "error"])
        for r in results:
            writer.writerow([r.url, r.status if r.status is not None else "", r.title,
                             "; ".join(r.matches), r.error])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Crawl the pages listed in a sitemap.")
    parser.add_argument("sitemap", help="URL of sitemap.xml or a sitemap index")
    parser.add_argument("--out", default="results.csv", help="CSV file to write (default: results.csv)")
    parser.add_argument("--workers", type=int, default=4, help="parallel workers (default: 4)")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="minimum seconds between requests to one host (default: 1.0)")
    parser.add_argument("--timeout", type=float, default=10, help="seconds per request (default: 10)")
    parser.add_argument("--retries", type=int, default=3, help="retries per page (default: 3)")
    parser.add_argument("--pattern", help="regular expression to search for in each page's HTML")
    parser.add_argument("--limit", type=int, help="crawl only the first N URLs")
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    if args.delay < 0 or args.timeout <= 0 or args.retries < 0:
        parser.error("--delay and --retries cannot be negative, and --timeout must be positive")
    return args


def main(argv=None, session_factory=make_session, sleep=time.sleep) -> int:
    args = parse_args(argv)
    try:
        pattern = re.compile(args.pattern) if args.pattern else None
    except re.error as exc:
        print(f"error: invalid --pattern: {exc}", file=sys.stderr)
        return 2
    try:
        urls = load_sitemap(session_factory(), args.sitemap, timeout=args.timeout,
                            retries=args.retries, sleep=sleep)
    except SitemapError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.limit is not None:
        urls = urls[: args.limit]
    print(f"{len(urls)} URLs to crawl", file=sys.stderr)

    crawler = Crawler(session_factory=session_factory, workers=args.workers, delay=args.delay,
                      timeout=args.timeout, retries=args.retries, pattern=pattern, sleep=sleep)

    def progress(done: int, total: int) -> None:
        if done % 25 == 0 or done == total:
            print(f"{done}/{total}", file=sys.stderr)

    results = crawler.crawl(urls, on_progress=progress)
    write_csv(results, args.out)

    blocked = sum(r.error == "blocked by robots.txt" for r in results)
    failed = sum(bool(r.error) for r in results) - blocked
    print(f"wrote {args.out}: {len(results) - blocked - failed} fetched, "
          f"{blocked} blocked by robots.txt, {failed} failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
