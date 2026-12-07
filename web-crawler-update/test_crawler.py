"""Offline tests: no test touches the network. A FakeSession serves canned responses."""
import csv
import re
import threading

import pytest
import requests

import crawler
from crawler import (Crawler, PageResult, Robots, SitemapError, Throttle, extract,
                     get_with_retries, load_sitemap, main, parse_sitemap, write_csv)

HTML = "<html><head><title> Hello </title></head><body>{}</body></html>"
URLSET = """<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://a.test/one</loc></url>
  <url><loc>https://a.test/two</loc></url>
  <url><loc>ftp://a.test/ignored</loc></url>
</urlset>"""
INDEX = """<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://a.test/s1.xml</loc></sitemap>
  <sitemap><loc>https://a.test/s2.xml</loc></sitemap>
</sitemapindex>"""


class FakeResponse:
    def __init__(self, status=200, text="", headers=None):
        self.status_code = status
        self.text = text
        self.headers = {"Content-Type": "text/html; charset=utf-8"} if headers is None else headers


class FakeSession:
    """Serves canned responses by URL. A list is served in order, and its last item repeats."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = {}

    def get(self, url, timeout=None):
        self.calls.append(url)
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(404)
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        if isinstance(route, Exception):
            raise route
        return route


def no_sleep(_seconds):
    pass


# sitemap parsing ---------------------------------------------------------------------

def test_parse_sitemap_urlset_keeps_only_http_urls():
    pages, children = parse_sitemap(URLSET)
    assert pages == ["https://a.test/one", "https://a.test/two"]
    assert children == []


def test_parse_sitemap_index_returns_children():
    pages, children = parse_sitemap(INDEX)
    assert pages == []
    assert children == ["https://a.test/s1.xml", "https://a.test/s2.xml"]


def test_load_sitemap_follows_index_and_removes_duplicates():
    session = FakeSession({
        "https://a.test/sitemap.xml": FakeResponse(text=INDEX),
        "https://a.test/s1.xml": FakeResponse(text=URLSET),
        "https://a.test/s2.xml": FakeResponse(text=URLSET.replace("two", "three")),
    })
    urls = load_sitemap(session, "https://a.test/sitemap.xml", sleep=no_sleep)
    assert urls == ["https://a.test/one", "https://a.test/two", "https://a.test/three"]


def test_load_sitemap_does_not_loop_on_self_reference():
    loop = INDEX.replace("s1.xml", "sitemap.xml")
    session = FakeSession({"https://a.test/sitemap.xml": FakeResponse(text=loop)})
    assert load_sitemap(session, "https://a.test/sitemap.xml", sleep=no_sleep) == []


def test_load_sitemap_raises_when_top_level_fails():
    session = FakeSession({})
    with pytest.raises(SitemapError):
        load_sitemap(session, "https://a.test/sitemap.xml", sleep=no_sleep)


def test_load_sitemap_skips_a_failed_child(capsys):
    session = FakeSession({
        "https://a.test/sitemap.xml": FakeResponse(text=INDEX),
        "https://a.test/s2.xml": FakeResponse(text=URLSET),
    })
    urls = load_sitemap(session, "https://a.test/sitemap.xml", sleep=no_sleep)
    assert urls == ["https://a.test/one", "https://a.test/two"]
    assert "s1.xml" in capsys.readouterr().err


# retries -----------------------------------------------------------------------------

def test_retry_recovers_after_503_and_backs_off_exponentially():
    session = FakeSession({"https://a.test/": [FakeResponse(503), FakeResponse(503), FakeResponse(200, "ok")]})
    sleeps = []
    response, error = get_with_retries(session, "https://a.test/", retries=3, backoff=1.0, sleep=sleeps.append)
    assert error is None and response.text == "ok"
    assert sleeps == [1.0, 2.0]


def test_retry_gives_up_and_reports_the_last_error():
    session = FakeSession({"https://a.test/": FakeResponse(503)})
    response, error = get_with_retries(session, "https://a.test/", retries=2, sleep=no_sleep)
    assert response is None
    assert error == "HTTP 503 after 3 attempts"
    assert len(session.calls) == 3


def test_retry_handles_connection_errors():
    session = FakeSession({"https://a.test/": [requests.ConnectionError("boom"), FakeResponse(200, "ok")]})
    response, error = get_with_retries(session, "https://a.test/", sleep=no_sleep)
    assert error is None and response.text == "ok"


def test_404_is_returned_not_retried():
    session = FakeSession({})
    response, error = get_with_retries(session, "https://a.test/missing", sleep=no_sleep)
    assert response.status_code == 404 and error is None
    assert len(session.calls) == 1


# throttle ----------------------------------------------------------------------------

def test_throttle_spaces_requests_to_the_same_host_only():
    sleeps = []
    throttle = Throttle(2.0, clock=lambda: 0.0, sleep=sleeps.append)
    throttle.wait("https://a.test/1")
    throttle.wait("https://a.test/2")
    throttle.wait("https://a.test/3")
    throttle.wait("https://b.test/1")
    assert sleeps == [2.0, 4.0]


# robots.txt --------------------------------------------------------------------------

def make_robots(response_or_error):
    return Robots(FakeSession({"https://a.test/robots.txt": response_or_error}))


def test_robots_disallow_rules_are_applied():
    robots = make_robots(FakeResponse(text="User-agent: *\nDisallow: /private\n"))
    assert robots.allowed("https://a.test/public/page")
    assert not robots.allowed("https://a.test/private/page")


def test_robots_404_allows_everything():
    assert make_robots(FakeResponse(404)).allowed("https://a.test/anything")


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_robots_auth_or_server_errors_block_everything(status):
    assert not make_robots(FakeResponse(status)).allowed("https://a.test/anything")


def test_robots_network_error_blocks_everything():
    assert not make_robots(requests.ConnectionError("down")).allowed("https://a.test/anything")


def test_robots_is_fetched_once_per_origin():
    session = FakeSession({"https://a.test/robots.txt": FakeResponse(text="")})
    robots = Robots(session)
    robots.allowed("https://a.test/1")
    robots.allowed("https://a.test/2")
    assert session.calls == ["https://a.test/robots.txt"]


# extraction --------------------------------------------------------------------------

def test_extract_title_and_unique_sorted_matches():
    html = HTML.format("v2.1 and v1.0 and v2.1")
    title, matches = extract(html, re.compile(r"v\d+\.\d+"))
    assert title == "Hello"
    assert matches == ["v1.0", "v2.1"]


def test_extract_keeps_hyphens_in_matches():
    # The first notebook version stripped every "-" from its matches, which corrupted
    # addresses such as first-last@example.com.
    html = HTML.format("mail first-last@example.com")
    _, matches = extract(html, re.compile(r"[\w.-]+@[\w.-]+\.\w+"))
    assert matches == ["first-last@example.com"]


def test_extract_without_title_or_pattern():
    assert extract("<p>no head</p>", None) == ("", [])


# crawling ----------------------------------------------------------------------------

def make_crawler(routes, **kwargs):
    session = FakeSession(routes)
    options = dict(session_factory=lambda: session, delay=0, backoff=0, sleep=no_sleep, workers=2)
    options.update(kwargs)
    return Crawler(**options), session


def test_crawl_skips_pages_blocked_by_robots_without_fetching_them():
    crawler_, session = make_crawler({
        "https://a.test/robots.txt": FakeResponse(text="User-agent: *\nDisallow: /private\n"),
        "https://a.test/ok": FakeResponse(text=HTML.format("fine")),
        "https://a.test/private/x": FakeResponse(text=HTML.format("secret")),
    })
    ok, blocked = crawler_.crawl(["https://a.test/ok", "https://a.test/private/x"])
    assert ok.status == 200 and ok.title == "Hello"
    assert blocked.error == "blocked by robots.txt" and blocked.status is None
    assert "https://a.test/private/x" not in session.calls


def test_crawl_records_errors_instead_of_raising():
    crawler_, _ = make_crawler({
        "https://a.test/robots.txt": FakeResponse(404),
        "https://a.test/down": FakeResponse(503),
    }, retries=1)
    [result] = crawler_.crawl(["https://a.test/down"])
    assert result.status is None
    assert result.error == "HTTP 503 after 2 attempts"


def test_crawl_does_not_parse_non_html_responses():
    crawler_, _ = make_crawler({
        "https://a.test/robots.txt": FakeResponse(404),
        "https://a.test/file.pdf": FakeResponse(text="<title>fake</title>", headers={"Content-Type": "application/pdf"}),
    })
    [result] = crawler_.crawl(["https://a.test/file.pdf"])
    assert result.status == 200 and result.title == ""


def test_crawl_returns_results_in_input_order():
    urls = [f"https://a.test/{i}" for i in range(30)]
    routes = {"https://a.test/robots.txt": FakeResponse(404)}
    routes.update({u: FakeResponse(text=HTML.replace("Hello", u)) for u in urls})
    crawler_, _ = make_crawler(routes, workers=8)
    results = crawler_.crawl(urls)
    assert [r.url for r in results] == urls
    assert [r.title for r in results] == [u for u in urls]


def test_workers_really_run_in_parallel():
    # Both requests must be in flight at the same time to get past the barrier.
    # With a single worker the second request never starts and the barrier breaks.
    barrier = threading.Barrier(2, timeout=3)

    class BarrierSession(FakeSession):
        def get(self, url, timeout=None):
            barrier.wait()
            return FakeResponse(text=HTML.format(url))

    session = BarrierSession({})
    two_workers = Crawler(session_factory=lambda: session, workers=2, delay=0,
                          respect_robots=False, retries=0, sleep=no_sleep)
    results = two_workers.crawl(["https://a.test/1", "https://a.test/2"])
    assert [r.status for r in results] == [200, 200]

    barrier.reset()
    one_worker = Crawler(session_factory=lambda: session, workers=1, delay=0,
                         respect_robots=False, retries=0, sleep=no_sleep)
    with pytest.raises(threading.BrokenBarrierError):
        one_worker.crawl(["https://a.test/1", "https://a.test/2"])


# output and command line -------------------------------------------------------------

def test_write_csv(tmp_path):
    path = tmp_path / "out.csv"
    write_csv([
        PageResult("https://a.test/1", 200, "One, with comma", ["x", "y"]),
        PageResult("https://a.test/2", error="blocked by robots.txt"),
    ], str(path))
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert rows[0] == {"url": "https://a.test/1", "status": "200", "title": "One, with comma",
                       "matches": "x; y", "error": ""}
    assert rows[1]["status"] == "" and rows[1]["error"] == "blocked by robots.txt"


def test_main_end_to_end(tmp_path, capsys):
    session = FakeSession({
        "https://a.test/sitemap.xml": FakeResponse(text=URLSET),
        "https://a.test/robots.txt": FakeResponse(text="User-agent: *\nDisallow: /two\n"),
        "https://a.test/one": FakeResponse(text=HTML.format("build v3.2")),
    })
    out = tmp_path / "results.csv"
    code = main(["https://a.test/sitemap.xml", "--out", str(out), "--delay", "0",
                 "--pattern", r"v\d+\.\d+"], session_factory=lambda: session, sleep=no_sleep)
    assert code == 0
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert [r["url"] for r in rows] == ["https://a.test/one", "https://a.test/two"]
    assert rows[0]["matches"] == "v3.2"
    assert rows[1]["error"] == "blocked by robots.txt"
    assert "1 fetched, 1 blocked by robots.txt, 0 failed" in capsys.readouterr().err


def test_main_honours_limit(tmp_path):
    session = FakeSession({
        "https://a.test/sitemap.xml": FakeResponse(text=URLSET),
        "https://a.test/robots.txt": FakeResponse(404),
        "https://a.test/one": FakeResponse(text=HTML.format("")),
    })
    out = tmp_path / "results.csv"
    main(["https://a.test/sitemap.xml", "--out", str(out), "--delay", "0", "--limit", "1"],
         session_factory=lambda: session, sleep=no_sleep)
    assert len(list(csv.DictReader(out.open(encoding="utf-8")))) == 1


def test_main_reports_a_bad_sitemap_and_a_bad_pattern(capsys):
    session = FakeSession({})
    assert main(["https://a.test/sitemap.xml"], session_factory=lambda: session, sleep=no_sleep) == 1
    assert main(["https://a.test/sitemap.xml", "--pattern", "("], session_factory=lambda: session) == 2
    assert "invalid --pattern" in capsys.readouterr().err


def test_main_rejects_out_of_range_workers():
    with pytest.raises(SystemExit):
        crawler.parse_args(["https://a.test/sitemap.xml", "--workers", "0"])
