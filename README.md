<picture><source media="(max-width: 767px)" srcset="assets/banner-mobile.svg"><img src="assets/banner.svg" alt="Flockara Job Portal: 1.1M+ collected postings, searched by keyword and meaning" width="100%"></picture>

**[Live site](https://jobs.flockara.com)** | [How it works](#how-it-works) | [Engineering notes](#engineering-notes) | [Run it](#run-it)

A private job search engine. It reads company job boards directly, keeps every posting in one database, and ranks them against your resume. It has collected **1.1M+ postings** over time from about 21,500 boards. About 545,000 were open on December 27, 2026.

[![Job Portal landing page](assets/landing.png)](https://jobs.flockara.com)

## How it works

<picture><source media="(max-width: 767px)" srcset="assets/flow-mobile.svg"><img src="assets/flow.svg" alt="Common Crawl helps find job boards, a scheduled sync reads seven platforms into SQLite, and full-text search plus title embeddings feed filters, resume ranking and the search page" width="100%"></picture>

Sources: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Workday and iCIMS.

## Engineering notes

- **Search by meaning, on your own machine.** Full-text search is paired with embeddings of 449,000+ job titles, so "cloud security" also finds "Security Engineer, Cloud Platform". No API and no cost per search.
- **Private ranking.** Resume scores are computed locally, with no AI service involved.
- **Fit you can test.** 46 labeled resume and job pairs, with 8 pass or fail checks, gate each release of the AI fit check (private preview).
- **Built to keep running.** Jobs share one lock, a missed sync is caught up within the hour, and a failing site is left alone for a while instead of being retried nonstop.
- **Change history.** The database records edits to a posting and when it closes.

## Stack

Python 3.12, FastAPI, httpx, SQLite with full-text search, and FastEmbed. Collecting jobs needs only two packages.

## Run it

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env                                     # set JOBPORTAL_CONTACT
./manage.sh initdb
./manage.sh discover --add greenhouse:stripe --no-common-crawl
./manage.sh sync --ats greenhouse
./manage.sh user add alex --admin                        # prints a password once
./manage.sh start
```

The [operations guide](docs/OPERATIONS.md) covers scheduling, accounts and deployment.

## About this repository

This is a public copy of a private repository, published as snapshots with personal data removed. That is why the commit history is short. Built with Claude Code as an implementation partner. I own the requirements, architecture, evaluation and releases.

---

Built by [Soma Sundar Mamilla](https://somasundar.dev) | [LinkedIn](https://www.linkedin.com/in/soma-mamilla) | [More projects](https://github.com/Sundar6264-ux)
