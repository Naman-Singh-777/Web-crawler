# Web-crawler

A command-line crawler that reads a site's sitemap, fetches every page it lists, and writes one CSV row per page with the status code, the page title, and any matches for a regular expression you give it.

```
pip install -r requirements.txt
python crawler.py https://example.com/sitemap.xml --out results.csv
python crawler.py https://example.com/sitemap.xml --pattern "v\d+\.\d+" --workers 4 --delay 1
```

## How it behaves

- It reads a plain sitemap or a sitemap index, follows child sitemaps up to three levels deep, and removes duplicate URLs.
- It fetches `robots.txt` once per site and skips disallowed pages. A 404 for `robots.txt` allows everything. A 401, 403, 5xx or network error blocks the whole site, so a flaky `robots.txt` never leads to crawling pages the owner may have disallowed. There is deliberately no switch to ignore it.
- Requests to the same host are spaced at least `--delay` seconds apart, even with several workers running.
- Connection errors and 429, 500, 502, 503 and 504 responses are retried with exponential backoff. A page that still fails gets a row with the error message instead of stopping the run.
- `--workers` sets the number of parallel threads. Each thread has its own `requests` session, and rows come out in sitemap order.
- Only responses with an HTML content type are parsed. The title comes from BeautifulSoup, and the regular expression runs over the raw HTML.

Options: `--out`, `--workers` (1 to 32, default 4), `--delay` (default 1.0), `--timeout` (default 10), `--retries` (default 3), `--pattern`, `--limit`.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

The tests run offline against a fake session. They cover sitemap parsing, retries and backoff, the per-host delay, `robots.txt` handling, CSV output, the command line, and a check that two workers really do run at the same time. GitHub Actions runs them on every push.

## Limits

- It does not read `.xml.gz` sitemaps, log in, run JavaScript, or follow links found on pages. It only visits URLs listed in the sitemap.
- The `Crawl-delay` line in `robots.txt` is ignored. Use `--delay` instead.
- The crawler is meant for sites you have permission to crawl. Collecting personal data such as email addresses from a site is not something this tool is for, so the example pattern above matches version numbers.

## The original notebook

`web_crawling_mt.ipynb` is the first version, a Colab notebook that visited the Thapar sitemap one page at a time and collected email addresses. It had no `robots.txt` check, no retries, and it removed hyphens from every match, which broke addresses that contained one. Its saved output shows a run stopped by hand at 403 of 4,342 pages. It is kept for reference, and `crawler.py` replaces it.
