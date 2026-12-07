# Web-crawler

A small Python notebook that reads a website's sitemap, fetches every page listed in it, and saves the email addresses it finds to a CSV file. It was written in Google Colab and is set up for the Thapar University sitemap (`https://thapar.edu/sitemap.xml`).

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Naman-Singh-777/Web-crawler/blob/main/web_crawling_mt.ipynb)

## What it does

1. Downloads `sitemap.xml` with `requests` and reads the `<loc>` entries with BeautifulSoup. For the Thapar sitemap that gives 4,342 URLs.
2. Fetches the pages one at a time with `requests-html`.
3. Runs an email regex over each page's HTML and keeps the unique matches in a set.
4. Writes the set to `Emails.csv` with pandas.

## Running it

Open the notebook in Colab with the badge above and run the cells in order. To crawl a different site, change the URL passed to `get_urls_of_xml`. The pip cell installs `requests-html` and `bs4`. The `re` and `request` installs in that cell fail and can be skipped, because `re` ships with Python and `requests` is already installed in Colab.

## Limitations

- It is sequential. Despite the `mt` in the file name, nothing runs in parallel. The saved run managed about one page per second.
- The saved output shows a run that was stopped by hand at 403 of 4,342 pages, so the notebook has no complete result.
- There is no rate limiting, no retry logic, and no `robots.txt` check.
- Every regex match goes through `.replace("-", "")`, so addresses that contain a hyphen are altered.
- There are no tests.

## Responsible use

Email addresses are personal data. Only run this against sites you have permission to crawl, and do not use the output for unsolicited mail.
