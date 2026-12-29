# Jobwatch

[![Build](https://github.com/egor-bondarev/jobwatch/actions/workflows/release.yml/badge.svg)](https://github.com/egor-bondarev/jobwatch/actions/workflows/release.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Jobwatch checks company career pages on a schedule and sends the jobs that match your keywords to Telegram. It reads job board APIs where it can and opens other pages in a real browser. When it cannot confirm a page's job list, it can ask Claude Code to write a scraping recipe, then tests that recipe before saving it.

![Results of a scan: three companies read through a job board API, and one page whose job list is marked as not confirmed](docs/admin-results.png)

The documentation and command line are in English; the digest and the web admin are in Russian. In the screenshot above, the first row reads "page, 159 positions, not confirmed", and the rest came from a job board API.

## What it does

- Reads Ashby, Greenhouse, Lever, Workday, BambooHR, and PeopleForce boards directly, and detects Ashby, Greenhouse, and Lever boards embedded in a company's own page.
- On other sites, follows pagination and `Load more` buttons and picks up job lists from the JSON the page loads.
- Marks new jobs, and warns when a site suddenly returns less than half the positions it had before.
- Searches the HireHi job aggregator through its API, with a table of countries and work formats to show or hide. This needs a HireHi PRO subscription.
- Runs from the command line, or as one process with a web admin and a schedule.

## How it works

```mermaid
flowchart TD
    A([Supported or known<br/>embedded board?]) -- yes --> C[Job board API]
    A -- no --> D([Recipe exists?])
    D -- yes --> E[Run the recipe<br/>in Chromium]
    D -- no --> F[Scan the page<br/>in Chromium]
    F -- embedded board found --> C
    F -- "not confirmed,<br/>Claude token set" --> H[Claude Code proposes<br/>a recipe, code tests it]
    H -- "failed, up to 3 attempts" --> H
    C & E & F & H --> M[Match titles against keywords]
    M --> T[Telegram digest] -- delivered --> S[(SQLite state)]
```

Jobwatch asks Claude Code about each page once, and again if the recipe stops finding all the jobs, at most twice a week. If no proposed recipe passes, the scan keeps the results it got from the page and the digest says so.

## Try it

To have an AI coding agent set it up with you, give it this prompt:

```text
Read AGENTS.md in https://github.com/egor-bondarev/jobwatch and help me set it up.
```

To do it yourself, follow the steps below.

You need Python 3.11 or later. From the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/playwright install chromium
.venv/bin/jobwatch scan --dry-run
```

This scans the sample configuration, Linear's job board, and prints the digest without sending it. To watch your own list, copy the sample and edit the copy, which takes precedence over the original:

```sh
cp jobwatch.yml jobwatch.local.yml
```

```yaml
companies:
  - name: Linear
    url: https://jobs.ashbyhq.com/linear
  - name: Example
    url: https://example.com/careers
    title_selector: a[href] h3  # optional, for pages the scanner misreads
keywords: [QA, SDET, Test Automation]
```

To run the web admin and the schedule in Docker, set `JOBWATCH_ADMIN_PASSWORD` and `TELEGRAM_BOT_TOKEN` in your shell, then start the published image and open <http://localhost:8090>:

```sh
docker run -d --name jobwatch --platform linux/amd64 -p 127.0.0.1:8090:8090 \
  -e JOBWATCH_ADMIN_PASSWORD -e TELEGRAM_BOT_TOKEN -v jobwatch-data:/data \
  ghcr.io/egor-bondarev/jobwatch:main
```

## Design decisions

**APIs before scraping.** A board API returns the full list of jobs and does not change with the page design. The cost is one small adapter per job board.

**The agent writes a recipe, not the results.** Claude Code explores a page once and returns a short YAML recipe, which later scans run without a model. It has browser tools only, with no shell or file access, and a recipe can contain just three kinds of action: click each match, click until gone, and scroll to the end. This keeps scans cheap and repeatable, but a recipe can break when the site changes. When it collects no jobs, or fewer than the page's counter shows, the scan asks for a new one.

**Code checks the agent's work.** The scraper runs every proposed recipe and compares the number of jobs with the page's own counter, if it has one, and with the agent's count. A failed check goes back to the agent as the reason for the next attempt. Attempts, pages per scan, and spending are all capped: a scan can spend at most $30, and spends nothing unless you give it a Claude token.

**State is saved only after delivery.** If Telegram is down, the jobs stay new and appear in the next digest. The cost is that a delivery that fails halfway repeats some messages.

**Uncertain results are labeled.** When only a guess at links and headings found the jobs, the system log marks the list as not confirmed.

**One process and one SQLite file.** The admin uses Python's standard HTTP server and starts each scan as a child process, so Chromium uses memory only during a scan. This suits one user on a home server, not a multi-user service.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests
```

The recipe and cookie banner tests drive a real Chromium against pages defined in the tests, and the admin tests send requests to a real HTTP server. Job board and HireHi responses, Telegram, and Claude Code are mocked, so the suite needs no accounts and spends nothing.

Each push to `main` builds the Docker image, runs the tests inside it, and launches Chromium in it with the network off. The image is published only if all of that passes.

## Limitations

- The web admin has one password and no HTTPS, so keep it on a network you trust.
- The admin is laid out for desktop browsers.
- Matching on company pages looks at job titles only, not at descriptions or locations. Only HireHi jobs are filtered by country and format.
- The published image is built for Linux/amd64.

## Documentation

- [Scanning reference](docs/scanning.md): configuration, supported boards, recipes, the Claude Code integration, change tracking, and HireHi
- [Running Jobwatch](docs/deployment.md): Telegram, the web admin, environment variables, and Docker
- [Instructions for AI agents](AGENTS.md): guided setup and rules for working on the code
- [Admin design notes](DESIGN.md): palette, layout, and principles

With the project open in Claude Code, `/jobwatch` runs a scan.

## License

[MIT](LICENSE)
