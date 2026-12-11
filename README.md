# Jobwatch

Jobwatch scans the career pages listed in a YAML file and sends a Telegram digest of jobs whose titles match at least one keyword. Each run includes all current matches, even if they appeared in a previous digest.

## Getting started

Run these commands from the repository root with Python 3.11 or later:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/playwright install chromium
cp jobwatch.yml jobwatch.local.yml
.venv/bin/jobwatch scan --dry-run
```

The scanner looks for `jobwatch.local.yml` in the current directory and falls back to `jobwatch.yml`. Use `--config` to select a different file. The selected file supplies the entire configuration.

### Finding jobs

Set the companies and keywords in your local configuration. The example searches Linear for QA roles. Add `Engineer` to try a broader search. Keywords are case-insensitive and match at word boundaries.

For job boards hosted on Ashby (`jobs.ashbyhq.com/<company>`), Greenhouse (`boards.greenhouse.io/<company>` or `job-boards.greenhouse.io/<company>`), Lever (`jobs.lever.co/<company>`), Workday (`<tenant>.wdN.myworkdayjobs.com/<site>`), BambooHR (`<company>.bamboohr.com/careers`), or PeopleForce (`<company>.peopleforce.io/careers`), the scanner reads the board's public API, or for PeopleForce its job list page, and ignores `title_selector`. If a company's careers page embeds a Greenhouse, Lever, or Ashby board, the scanner notices the board when the page loads it and from then on reads the board's API instead of the page.

On other sites, the scanner checks links, headings, and buttons by default. To target a specific job title element, set the company's `title_selector` to a CSS selector. The scanner follows links to the full job list, clicks `Load more`, and follows `Next` buttons or `rel="next"` links, collecting matches at each step. For a job list embedded in an iframe, use the iframe URL. The scanner also reads job lists from the JSON responses the page loads, which adds jobs that the page keeps hidden, such as those behind tabs or collapsed sections. A JSON list counts only when its field name, or the request path for generic fields such as `data`, mentions jobs, vacancies, positions, openings, postings, or careers.

### Recipes

When the automatic scan misses jobs on a site, describe how to reveal its full list in a recipe. Save it in the `recipes` directory as the company name in lowercase, with each run of other characters replaced by `-`. For example, `Acme Corp` uses `recipes/acme-corp.yml`. Use `--recipes` to choose a different directory. A company on a supported job board ignores its recipe.

```yaml
titles: .vacancy-card h3          # the job titles; required
expect_count: '#vacancies-total'  # optional: an element with the total number of jobs
no_jobs: 'p:has-text("No open roles")'  # optional: the message a page shows when it has no openings
steps:                            # optional, run in order
  - click_each: '[role="tab"]'    # click every match once, such as department tabs
  - click_each: details > summary # or collapsed sections
  - click_until_gone: button:has-text("Load more")
  - scroll_to_end: .vacancy-card  # scroll until no more cards load
```

Selectors use [Playwright syntax](https://playwright.dev/docs/locators), so CSS and `:has-text()` both work. The scanner collects titles after the page loads and after every click or scroll. If `expect_count` is set and the recipe collects a different number of titles, the digest reports both numbers. If `no_jobs` is set, a page that shows that message has no openings; a page with neither titles nor the message fails the check. A recipe that is invalid or that fails is reported as a failed check for that company.

### Writing recipes with Claude Code

If [Claude Code](https://claude.com/claude-code) is installed and signed in, it can write a recipe for you:

```sh
.venv/bin/jobwatch recipe "Acme Corp"
```

Claude Code opens the company's page in a headless browser through the [Playwright MCP server](https://github.com/microsoft/playwright-mcp), which `npx` downloads on first use (Node.js 20 or later). It gets the browser tools and no others, so it cannot run commands or edit files. The scanner then tests the proposed recipe. It saves the recipe only if the recipe collects at least one job, or finds the page's no-openings message, matches `expect_count` when set, and finds at least as many jobs as Claude Code counted. Otherwise, the scanner tells Claude Code what went wrong and asks again, up to `--attempts` times (3 by default). If the site refuses the page with an HTTP error, such as a rate limit, the scanner stops without asking again. Each attempt may spend up to `--budget` US dollars (2 by default). If the company already has a recipe, Claude Code is asked to fix it. Review the saved file before relying on it.

A scan can also ask Claude Code by itself. When `CLAUDE_CODE_OAUTH_TOKEN` (create one with `claude setup-token`) or `ANTHROPIC_API_KEY` is set and `claude` is installed, a scan that cannot confirm a company's job list asks for a recipe for that page, the same way as `jobwatch recipe`. It asks about each page once, whatever the outcome, and about at most five pages per scan. These recipes are saved in `agent-recipes` next to the state database; a recipe of the same name in the recipes directory takes precedence. The digest lists every request under **Вызовы ИИ**: whether a recipe was found, after how many attempts, and why not. A request is remembered only when the digest is delivered, so a dry run asks again.

### Sending results to Telegram

Set the bot token in the `TELEGRAM_BOT_TOKEN` environment variable or in `telegram.bot_token` in your local configuration. To use a different environment variable, put its name in `telegram.bot_token_env`. Set the chat ID in `TELEGRAM_CHAT_ID` or in `telegram.chat_id`.

Open a chat with the bot, press **Start**, and run the scan again without `--dry-run`. Add `--debug` to receive PNG screenshots of the job list and each matching job that has its own page. For jobs without a separate page, the digest includes the exact title and a link to the list. If a site is unavailable, the scanner continues with the remaining companies and exits with status 1.

### Tracking changes

The scanner keeps its state in `jobwatch.db`, an SQLite file in the current directory that is created on the first run. Use `--db` to choose a different file. The digest marks jobs that no earlier digest included with 🆕. If a site returns less than half the positions of its previous successful check from the same source, the digest warns that the source may need attention. The results page in the web admin marks a site whose job list cannot be confirmed: no supported job board, recipe, `title_selector`, or JSON job list found it, so the jobs come only from guessing at links and headings, and some matches may not be jobs. Adding a recipe usually confirms the list. A dry run or a failed delivery saves nothing, so its jobs stay marked as new.

To scan on a schedule, run the web admin described below, or add the command to cron using absolute paths to the executable and configuration file. Make sure the cron process has access to the bot token and chat ID.

## Web admin

`jobwatch serve` runs a settings page and the scan schedule in one process. The page sets the companies, keywords, Telegram chat ID, and the days and times to scan, starts a scan on request, and opens the results of the last scan on a separate page, failures first. Each scan runs `jobwatch scan` as a child process, so Chromium runs only while a scan does. The settings are stored in the state database, next to the scan history.

```sh
JOBWATCH_ADMIN_PASSWORD=... TELEGRAM_BOT_TOKEN=... .venv/bin/jobwatch serve
```

The page listens on `127.0.0.1:8090` by default; use `--host` and `--port` to change that. It asks for the password in `JOBWATCH_ADMIN_PASSWORD` (any user name) and does not start without one. It does not use HTTPS, so expose it only on a network you trust. The bot token is read from `TELEGRAM_BOT_TOKEN` and is never stored or shown on the page. To start from an existing configuration, paste the YAML file under **Импорт из YAML**; a `bot_token` in it is ignored.

Scan times use the local time zone of the process, set by `TZ` in a container. If the admin was not running at a scheduled time, it scans once when it starts again. A scan still running at a scheduled time, such as one started from the page a minute earlier, counts for that time. `/healthz` answers without a password. Each request is logged to stderr as one line with the time, client address, method, path, status, and duration; headers, the query string, and form data are not logged.

The page is built for a desktop browser in a light theme. Adding and deleting keyword and company rows, and searching and sorting the companies, need JavaScript; nothing changes until you save.

## Docker

```sh
docker build -t jobwatch .
docker run -d --name jobwatch -p 8090:8090 -e TZ=Asia/Tashkent \
  -e JOBWATCH_ADMIN_PASSWORD -e TELEGRAM_BOT_TOKEN -v jobwatch-data:/data jobwatch
```

The image runs the web admin on port 8090. The settings and the state are kept in `/data/jobwatch.db` on the `jobwatch-data` volume. Recipes are read from `/data/recipes`, and the recipes scans ask Claude Code for are kept in `/data/agent-recipes`. The image includes Claude Code, Node.js, and the Playwright MCP server; scans use them only if a Claude token or API key is passed, as described in [Writing recipes with Claude Code](#writing-recipes-with-claude-code).

To run one scan from a file instead, override the entry point:

```sh
docker run --rm -i -e TELEGRAM_BOT_TOKEN -e TELEGRAM_CHAT_ID -v jobwatch-data:/data --entrypoint jobwatch \
  jobwatch scan --db /data/jobwatch.db --recipes /data/recipes --config /dev/stdin --dry-run < jobwatch.local.yml
```

To write one recipe in Docker, pass the token and override the entry point:

```sh
docker run --rm -i -e CLAUDE_CODE_OAUTH_TOKEN -v jobwatch-data:/data --entrypoint jobwatch \
  jobwatch recipe --recipes /data/agent-recipes --config /dev/stdin "Acme Corp" < jobwatch.local.yml
```

Pushes to `main` test the Linux/amd64 image and publish it to GHCR with a release manifest. Publishing a release and selecting it for deployment on Acer are separate operations.

With the project open in Claude Code, `/jobwatch` runs the same local CLI.

## Running the tests

```sh
.venv/bin/python -m unittest discover -s tests
```
